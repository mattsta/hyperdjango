# Organizations

An opt-in layer that gives an application _organizational users_: accounts that
belong to organizations, with per-organization roles, organization-owned API
keys, plans and seats, and usage that rolls up from the member to the
organization.

It is the membership authority the other subsystems consume. Tenancy isolates
rows by tenant, RBAC decides what a user may do, metering counts what they used,
rate limiting shapes how fast — each needs an answer to "does this caller
actually belong to this organization?", and `hyperdjango.orgs` is the one place
that answers it.

Nothing here runs unless you install it. An application that never imports
`hyperdjango.orgs` creates no table, registers no middleware and pays no
per-request cost: `request.api_principal` is `None` and `request.user.org_id` is
`None` on every request.

---

## The two product shapes

One `OrgPolicy` selects the shape; the rest of the code is identical.

| Product shape                                                                     | Policy                                                                                                                                            |
| --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| GitHub-like — global accounts, personal and company organizations, free switching | `MembershipMode.MULTI`, `SignupMode.OPEN`, `personal_org=True`, `require_org=False`                                                               |
| Organization-first SaaS — invite-only, one organization per user                  | `MembershipMode.SINGLE`, `SignupMode.INVITE`, `personal_org=False`, `require_org=True`, `allow_switch=False`, `exempt_paths=(...)` for onboarding |
| Marketplace — many organizations, creation gated                                  | `MembershipMode.MULTI`, `SignupMode.INVITE`, `require_org=True`                                                                                   |

`MembershipMode.SINGLE` is enforced at the write: a second active membership is
refused by `OrgService`, and resolution short-circuits because the only
membership is the active one. Every other subsystem is policy-agnostic.

---

## Quick start

```python
from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import get_setting
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.orgs import OrgPolicy, Plan, PlanRegistry, install_organizations
from hyperdjango.tenancy import TenantMixin

app = HyperApp(title="acme", database=get_setting("DATABASE_URL"))

plans = PlanRegistry()
plans.register(
    Plan(name="free", seats=3, entitlements=frozenset({"api"}), rate_tier="free"),
    default=True,
)


class Project(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "projects"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()


app.use(SessionAuth.from_settings())
orgs = install_organizations(app, policy=OrgPolicy.from_settings(), plans=plans)


@app.get("/projects")
@guard(Require.org_member())
async def list_projects(request):
    # Already filtered to the caller's organization: nothing to pass, nothing
    # to remember.
    return {"projects": [p.name for p in await Project.objects.all()]}


@app.delete("/projects/{project_id:int}")
@guard(Require.org_role("admin"))
async def delete_project(request, project_id: int):
    await Project.objects.filter(id=project_id).delete()
    return {"deleted": project_id}
```

`install_organizations` returns the [`OrgService`](#the-write-authority) every
membership mutation goes through.

### Installation order

Middleware runs in installation order, and each link reads what the one before
it established:

```
SessionAuth → OrgAPIKeyAuth → TenantMiddleware → MeteringMiddleware → your middleware → rate limits → routes
```

So `install_organizations` must be called **after** the application's
`SessionAuth` — membership is read from the session, which does not exist yet
before it — and **before** any middleware of yours that reads the tenant. Both
halves are enforced rather than documented, and by two different mechanisms.
The relative POSITION is a declared
[`MiddlewareOrder`](#middleware-ordering-facts) fact — `TenantMiddleware` and
`MeteringMiddleware` state that they sit inside an `IdentityEstablisher`, which
`SessionAuth` and `OrgAPIKeyAuth` both are — so the stack validator refuses the
wrong order at startup, including a `SessionAuth` added _after_ this call.
Installing with no `SessionAuth` at all raises here, because an invitation is a
bearer credential signed with the application's own session signer and there is
nothing to sign one with; so does installing twice onto one application, or
installing onto an application that already has a `TenantMiddleware` of its own.

A rate limiter belongs at the end of that chain, not the start. Its key function
names the caller, so one installed outside `SessionAuth` sees no `request.user`
and collapses every signed-in caller into a single anonymous bucket.
`RateLimitMiddleware`, `TieredRateLimitMiddleware` and
`RuleBasedRateLimitMiddleware` all declare that as a
[`MiddlewareOrder`](#middleware-ordering-facts) fact, so the application refuses
to boot in the wrong order.

### Middleware ordering facts

Every middleware class in the framework declares a `middleware_order` class
attribute — a `MiddlewareOrder(after=..., before=..., reason=...)` naming the
capability markers it has to sit inside or outside of. `IdentityEstablisher`
(`SessionAuth`, `APIKeyAuth`) and `BodyEncoder` (`CompressionMiddleware`) are
the two markers that ship. `MiddlewareStack.validate()` enforces every
declaration once at startup, from the one boot sequence both serving paths
share, and a violated constraint is a hard refusal naming the two middlewares
and the fix. A class with no constraint declares that too, with the reason it
has none — so "this middleware may go anywhere" is a statement someone made,
not an omission.

`install_organizations` accepts:

| Argument                        | Effect when given                                                                                                                                                                                                                                                                                                                    |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `policy`                        | The product shape. Defaults to `OrgPolicy.from_settings()`.                                                                                                                                                                                                                                                                          |
| `plans`                         | A `PlanRegistry`. New organizations get the default plan and seats are enforced. Each plan's `rate_tier` becomes available through `make_plan_tier_resolver`, which your application hands to its own `TieredRateLimitMiddleware` — the installer registers no rate limiter. Without a registry the layer is unplanned and unseated. |
| `api_key_model`                 | Your concrete `OrgAPIKeyMixin` model. Installs `OrgAPIKeyAuth`, creates the table and its indexes at startup, and revokes a removed member's keys with their membership.                                                                                                                                                             |
| `meter_engine`                  | A `MeterEngine`. Installs `MeteringMiddleware`, creates the metering tables, and declares the `HTTP_REQUESTS_METER` meter every request is recorded against. Only at server startup — see `ensure_org_meters` below.                                                                                                                 |
| `enforce_quotas`                | Whether that middleware reads the quotas your plans project. Defaults to `ORG_ENFORCE_QUOTAS` (`True`). Passing `False` while any plan declares an `Enforcement.REJECT` limit is refused at install time, naming the offending limits.                                                                                               |
| `admin`                         | An admin site to register the organization models on.                                                                                                                                                                                                                                                                                |
| `mount_routes`, `routes_prefix` | Mount the [built-in JSON API](#routes). Defaults to mounting under `/api`.                                                                                                                                                                                                                                                           |

The database is resolved at each use, not captured at install time: the service
writes through the application's own pool as soon as that pool is open, and
falls through to `hyperdjango.database.get_db()` — the same self-connecting
authority the ORM uses for a query that binds no handle — while it is not. So
installing before anything is connected is fine, and an in-process `TestClient`
application, which never runs the server lifespan that opens the pool, serves
organization requests without an explicit `connect()`.

Installation is per process. `uninstall_organizations(app)` removes one — its
middleware, its startup hook, the login-time enricher and the personal
organization hook — which tests use when they build several applications in one
process; production installs once and never calls it.

### Settings

The layer reads these through `get_setting`, the only environment boundary. The
first ten are the policy — `OrgPolicy.from_settings()` reads them; the rest are
limits the API-key middleware, the service, the session and the installer read
where they apply. They are in [Tuning](tuning.md#organizations) with the rest of
the platform's knobs.

| Setting                       | Default               | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| ----------------------------- | --------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `ORG_MEMBERSHIP`              | `"multi"`             | `"multi"` or `"single"`: how many organizations one user may belong to.                                                                                                                                                                                                                                                                                                                                                                                                        |
| `ORG_SIGNUP`                  | `"open"`              | `"open"` or `"invite"`: whether any authenticated user may create an organization.                                                                                                                                                                                                                                                                                                                                                                                             |
| `ORG_PERSONAL`                | `False`               | Auto-create a personal organization for each new user. Requires `"multi"`, and requires `ORG_SIGNUP="open"`: a personal organization is created with the brand-new user as the actor, whom invite-only signup refuses, so `install_organizations` refuses the combination rather than failing once per signup inside a swallowed signal.                                                                                                                                       |
| `ORG_REQUIRE`                 | `True`                | Deny an authenticated request that resolves to no organization.                                                                                                                                                                                                                                                                                                                                                                                                                |
| `ORG_ALLOW_SWITCH`            | `True`                | Honor an explicit organization selection from the request.                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `ORG_HEADER`                  | `"x-org-id"`          | The header carrying that selection, as a slug or an id.                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `ORG_PATH_PREFIX`             | `""`                  | Routing prefix for organization-scoped URLs, such as `"/o/"`. Empty disables path selection.                                                                                                                                                                                                                                                                                                                                                                                   |
| `ORG_EXEMPT_PATHS`            | `""`                  | Comma-separated request-path prefixes `ORG_REQUIRE` does not apply to, such as `"/onboarding/,/api/invites/"`. Each must start with `/`.                                                                                                                                                                                                                                                                                                                                       |
| `ORG_DIRECT_ADD`              | `False`               | Adding an existing user who is not a member makes them one at once. Off: `add_member` issues an invitation bound to their account, which they accept. A site superuser or an `organization.operate` account adds directly either way. |
| `ORG_INVITES_RESERVE_SEATS`   | `False`               | Every live invitation for a seat role holds a seat until it is accepted, withdrawn or expires, so an invitation the plan could not honour is refused when it is issued. |
| `ORG_API_KEY_CACHE_TTL_SECONDS`       | `5` (range `0`–`300`) | Seconds `OrgAPIKeyAuth` reuses a verified key's immutable facts. The one setting here with a security consequence: it bounds how long a revocation made by _another process_ keeps working, which is why it has a maximum. `0` disables the cache, making every revocation immediate at the cost of one lookup per call. A value outside the range is refused when the middleware is built, naming the setting. See [Key verification is cached](#key-verification-is-cached). |
| `ORG_API_KEY_MAX_LIFETIME_SECONDS`    | `None`                | Furthest ahead, in seconds, that a key's `expires_at` may reach. `None` imposes no maximum; a deployment with a rotation policy states it here (`31536000` for "no key lives past a year") and `create_api_key` enforces it. An expiry is always required to be a readable timestamp in the future, whatever this is set to.                                                                                                                                                      |
| `ORG_INVITES_PER_HOUR`        | `100`                 | Most invitations (issued or resent) one organization sends in any hour, counted from its audit trail; `none` disables the limit (`0` is refused). Past it, `InviteRateLimitError` (429). |
| `ORG_SESSION_MAX_MEMBERSHIPS` | `50`                  | Most membership entries materialized into one session; `none` disables the cap (`0` is refused). See [Bounding the membership list](#bounding-the-membership-list).                                                                                                                                                                                                                                                                                                                                |
| `ORG_ENFORCE_QUOTAS`          | `True`                | Whether the installer's metering middleware reads the quotas your plans project. See [Usage and quotas](#usage-and-quotas).                                                                                                                                                                                                                                                                                                                                                    |

A service that decides its shape in code starts from the shape rather than the
five knobs: `OrgPolicy.preset(OrgShape.ORG_FIRST)` is single membership,
invitation-only signup, no personal organization, no switching and
`require_org`; `OrgPolicy.preset(OrgShape.WORKSPACES)` is many memberships,
open signup, a personal organization per account, switching and no
`require_org`. Keyword overrides change only the fields that are the service's
own decision, are validated like any policy, and a name that is not a policy
field is a `TypeError`. `OrgShape.for_membership("single" | "multi")` maps a
membership setting to its shape:

```python
policy = OrgPolicy.preset(OrgShape.ORG_FIRST, exempt_paths=("/onboarding", "/logout"))
policy = OrgPolicy.preset(
    OrgShape.for_membership(config.membership),
    signup=SignupMode.INVITE,
    personal_org=False,
)
```

Every `OrgPolicy` field is also a constructor argument, and `exempt_paths` is a
tuple of prefixes there.

---

## Membership and roles

Four tables, created by `ensure_org_tables` (and `ensure_org_tables_sync` for a
migration cursor; `drop_org_tables` and `drop_org_tables_sync` undo them).
`ORG_MODELS` lists the models. The compound and partial indexes a field
declaration cannot express live in each model's `Meta.indexes`, so `hyper setup`
creates them like every other index.

| Model          | What it holds                                                                                                                                                      |
| -------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `Organization` | The tenant: slug, name, owner, `is_personal`, free-form `settings`. Organizations are flat (structure inside one is teams). Whether it is in service is its status timeline, not a column — see [Lifecycle](#lifecycle). |
| `Membership`   | The single answer to "does this user belong here": user, organization, `MembershipState` (`ACTIVE`, `SUSPENDED`; an invitation is an `OrgInvite`, never a membership) and whether it is the user's default. |
| `OrgInvite`    | An outstanding invitation: email, role, expiry, and the _hash_ of its token.                                                                                       |
| `SubscriptionPeriod` | One period of an organization's binding to a plan name — plan, seats, state, `[valid_from, valid_until)`; what holds now is the period containing now. |

Roles are deliberately **not** a column on `Membership`. They are RBAC group
grants scoped to the organization, so RBAC stays the one permission authority
and a user can be an admin in one organization and a viewer in another. See
[RBAC](rbac-tutorial.md#13-roles-scoped-to-a-tenant).

`ensure_org_roles` seeds four global role templates and the permissions they
carry — `ORG_PERMISSIONS` is the permission list, `ORG_ROLE_PERMISSIONS` the
matrix — and writes each template's **rank** onto its group:

| Role      | Rank | Permissions                                                                        |
| --------- | ---- | ---------------------------------------------------------------------------------- |
| `owner`   | 100  | every organization permission except the two operator permissions (`organization.operate`, `subscription.admin`) |
| `admin`   | 50   | view and change the organization, add, remove and re-role members, create and manage API keys, read the audit trail |
| `billing` | 20   | view the organization, read the subscription and its bill (`subscription.view`), change the subscription |
| `member`  | 10   | view the organization, create API keys and revoke the ones they created (`apikey.create`); revoking anyone else's needs `apikey.manage` |

### The role catalog and the rank ceiling

The roles an organization may grant are a catalog, `hyperdjango.orgs.roles`: the
four templates plus every role an application declares with
`register_org_role(name, rank=..., permissions=())` (an `OrgRole`;
`org_roles()` lists them, `org_role(name)` reads one). `ensure_org_roles` —
which the installer runs at startup — creates one global group per catalog
role and writes its rank into `Group.org_rank`.

**An organization role is its own group.** The `admin` template is stored as
the group `org:admin` (`role_group_name("admin")`), never as `admin`: the
`org:` namespace belongs to organization roles, and the `hyper_groups` CHECK
`chk_hyper_groups_org_role_namespace` ties it to `org_rank`, so no writer — an
import, an admin form, a raw `INSERT` — can make a platform group that reads as
an organization role or the reverse. A deployment's own site-wide `admin`
group (the platform's convention for a site administrator,
`Require.role("admin")`) is therefore a different row, and installing
organizations leaves it and every grant of it exactly as they were. Clients
never see the namespace: routes, the session's `org_roles`,
`Require.org_role("admin")`, the CLI and the admin all speak the catalog name
(`role_of_group("org:admin") == "admin"`).

```python
from hyperdjango.orgs import register_org_role

register_org_role("team_lead", rank=40)
register_org_role("agent", rank=30)
```

**Only an organization role exists inside an organization.** A group carrying
`org_rank` is an organization role; any other group — `staff`, `superuser`, an
application's site-wide role — is refused by name by `add_member`, `set_roles`
and `invite`, so nobody administering an organization can hand out a platform
group scoped to it.

**An organization role is granted inside an organization only.** A grant of one
with no organization scope grants nothing: the permission checker leaves such
grants out of every scope it resolves, and `PermissionChecker.grant_role(...,
tenant=None)` / `add_user_to_group` refuse to write one (`OrgRoleScopeError`).

**The two kinds do not mix, in either direction.** Inside an organization a
catalog name means the organization role: a site administrator's own `admin`
group does not answer `Require.org_role("admin")` in the organizations its
holder joins (a global platform role under any other name — a site-wide
`support` — still holds in every organization, `org_role_set` is the one rule).
And an organization role never reaches the site-wide scope through the group
hierarchy: a platform group may not have an organization role as parent or
ancestor (`set_group_parent` and `create_group` raise `GroupKindError`), and
the permission checker's role-tree walk stops at such an edge wherever it
exists, so a platform group parented under `org:admin` by any writer carries
none of its permissions. An organization role may inherit from a platform
group.

**The rank bounds who confers what.** An actor grants, withdraws, invites for,
resends or withdraws an invitation for only roles at or below the highest rank
they hold in that organization, and adds, re-roles, removes or suspends only a
member whose rank does not exceed theirs. `owner` holds the top rank alone, so
only an owner confers ownership (or `transfer_ownership` hands it over), and an
admin can neither make themselves owner nor demote, remove or suspend one. A
site superuser is unbounded. Refusals are `OrgAuthorizationError` (403).

An organization may also own custom roles, defined through the write
authority: `OrgService.create_role(actor, org, "agent", rank=30,
permissions=["organization.view", "apikey.create"])`, `update_role(...,
rank=, permissions=)` and `delete_role(...)` (`POST`/`PATCH`/`DELETE
/orgs/{slug}/roles`). They require `organization.change`, and nobody raises
their own authority through them: the rank must be STRICTLY below the actor's
own highest rank in the organization, and every permission must be one the
actor holds there, one that exists, and never an operator permission. The name
is new — not a catalog role's, not another role the organization owns. A
permission change reaches every holder's session through the policy
generation (one row, however many hold it); a role is deleted only when nobody
holds it and no live invitation confers it (409 otherwise); every change is in
the organization's audit trail. The role is a group owned by the organization
(`tenant_kind` + `tenant_id` = `TenantKey.org(id)`), under the organization namespace, and is granted, ceilinged
and seat-counted like every other organization role.

`OrgService.role_catalog(actor, org)` (`GET /orgs/{slug}/roles`) is what a
role picker reads: every role the organization may grant — the catalog's and
its own — highest rank first, as `RoleCatalogEntry(name, rank, permissions,
assignable, owned)`, with the permissions its group actually carries and
`assignable` true for the roles at or below the caller's own rank.

`normalize_slug` is the one slug rule (lowercase, `[a-z0-9-]`, collapsed
separators); `OrgService.create_org` applies it so a slug means the same thing
everywhere.

---

## The session, the principal and the resolver

### Session shape

Membership is materialized **once, at login** by `enrich_session_with_orgs`,
registered by `install_session_enrichment` (and removed by
`uninstall_session_enrichment`). The session gains five reserved keys, which
application code cannot write through the `request.session` bridge:

| Key               | Contents                                                                                                                                                                                                                                                                     |
| ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `orgs`            | One entry per active membership, in the JSON form of `MembershipEntry`; each entry's `roles` are that organization's grants plus the user's global roles. At most `ORG_SESSION_MAX_MEMBERSHIPS` of them — see [Bounding the membership list](#bounding-the-membership-list). |
| `orgs_total`      | How many active memberships there are. Equals `len(orgs)` unless the cap truncated the list.                                                                                                                                                                                 |
| `active_org_id`   | The organization this session acts in by default, or `None`.                                                                                                                                                                                                                 |
| `org_roles`       | Role names in the active organization, global roles included.                                                                                                                                                                                                                |
| `org_permissions` | Permission codenames effective in the active organization.                                                                                                                                                                                                                   |

`SessionUser`, `User` and `AnonymousUser` expose the same typed surface —
`org_id`, `orgs`, `org_roles`, `in_org_role()`, `has_org_perm()` — so guards
never branch on the user type. `user.orgs` is a `tuple[MembershipEntry, ...]`,
decoded once when the session user is built:

```python
from hyperdjango.auth.user import MembershipEntry  # id slug name default roles

for entry in request.user.orgs:
    if entry.default and "owner" in entry.roles:  # roles is a frozenset[str]
        ...
entry.to_session()  # the JSON form the session stores
```

`MembershipEntry.to_session()` / `.from_session()` are the only two places that
know the wire keys. Read the attributes, never the dict: which container the
session store round-trips `roles` through must not change an authorization
answer, and that single decode is what guarantees it does not.

Changing the active organization is a session **rebuild**, never an in-place
mutation: `switch_active_org(user_id, db, org_id, **extra)` returns a new session
dict, and `OrgService.switch` wraps it and announces the change. Roles and
permissions therefore can never disagree with the organization they were
computed under.

A rebuild replaces what it recomputes and **preserves everything else**. The
four routes that rebuild — create-organization, accept-invitation, switch and
transfer-ownership — pass the caller's current session through
`carry_forward_session()`, so an application's own session keys (a locale, a
cart, a product-specific identity field) survive. Only the derived keys are
recomputed: `groups`, `permissions`, `field_access`, the five above, and the
auth-hash and auth-epoch stamps. Carrying those forward would defeat the reason
the session is being rebuilt.

Each of those routes also **re-issues the session cookie in the same response**,
because each changes the caller's own membership or roles and so invalidates
their live sessions. Transfer is the least obvious of the four: handing the
organization to somebody else revokes your own `owner` role, and without the
re-issue your next request would arrive anonymous.

### Bounding the membership list

Every entry in `orgs` travels with the session — into its store row, and into
the cookie when the store is cookie-backed. A user who belongs to thousands of
organizations would otherwise make every one of their sessions proportional to
a number the deployment does not control.

`ORG_SESSION_MAX_MEMBERSHIPS` (default `50`; `none` disables the cap) bounds it.
The active organization is always kept, whatever its position; the rest fill the
budget in organization-id order, so the bounded set is stable between logins.
`orgs_total` — and the field of the same name on `GET /orgs/` — reports the true
count, which is what a switcher needs in order to know its list is a page of a
longer one.

A membership outside the cap is still a membership. `POST /orgs/{slug}/switch`
verifies it against the database and rebuilds the session with that organization
active, which is how a capped session reaches one it does not list.

A per-request claim (the `ORG_HEADER` selection, or the path prefix) reaches one
too. `OrgResolver.resolve_or_lookup` — what `install_organizations` hands
`TenantMiddleware` — answers from the session, and falls through to one indexed
read for the single case the session cannot answer: a claim naming a membership
the cap left out. The fall-through costs nothing on every other request, because
it happens only when the session is AT the cap (below it, nothing was omitted),
only when the policy allows switching, and only for a session caller — so a
client sweeping slugs it does not hold buys no database traffic.

The membership it finds carries no roles; `Require.org_role` and
`Require.org_permission` still answer from the session, so a request that needs
authorization inside such an organization should switch into it.

### Principal

`OrgPrincipal` is what a request acts as: `org_id`, the `user_id` behind it,
`scopes`, `via`, `org_roles` and `org_permissions`. An API key sets
`request.api_principal` and `request.user` to the same principal;
`current_principal(request)` projects a session user into the same shape, so
downstream code consumes one type — and is the handler API for "who is acting
in THIS organization", since it answers for the organization the request is
scoped to rather than the session's active one. A session principal's scopes are
`{"*"}` (a person is not scope-limited), so one `has_scope(principal.scopes,
...)` answers for both callers; its `org_permissions` are the session's when the
organization is the active one and empty otherwise.

`via` is a `PrincipalVia` (`hyperdjango.auth`), and every principal type
answers it, so application code tells a person from a machine with
`request.user.via` and never reads `request.api_principal` (a gate refuses it
under `services/`):

| `request.user` is…                              | `via`       | `id`                 |
| ----------------------------------------------- | ----------- | -------------------- |
| a session (`SessionUser`) or a loaded `User`    | `SESSION`   | the account          |
| a member's organization key, a user-owned key   | `API_KEY`   | the member / owner   |
| an organization-owned key (a service account)   | `SERVICE`   | `None` — nobody's    |
| nobody (`AnonymousUser`)                        | `ANONYMOUS` | `None`               |

It is a string enum, equal to and serialized as `"session"`, `"api_key"`,
`"service"` or `"anonymous"`.

`current_org()` returns the `TenantRef` scoping this request when it is an
organization (`kind is TenantKind.ORGANIZATION`, re-exported here as
`ORG_TENANT_TYPE`), and `org_context(org_id)` activates one for background work
and tests.

A tenant of any other kind is not an organization and is not a reason to name
one: `current_org()` returns `None` for it, and `request_org_id()` raises
`TenantKindMismatch` (a 409) rather than falling back to the session's active
organization — the rows that request reads come from the other scope, so
throttling, billing and attribution against the session's organization would
describe work that did not happen there.

```python
from hyperdjango.orgs import current_org, current_principal, org_context


async def audit(request):
    principal = current_principal(request)
    return {"org": current_org().tenant_id, "via": principal.via}


async def nightly_rollup(org_id: int):
    with org_context(org_id):
        ...  # every query in here is scoped to that organization
```

### Resolver and the security model

`make_org_resolver(policy)` builds the `OrgResolver` `TenantMiddleware` runs —
hand it `resolver.resolve_or_lookup`, which is what `install_organizations`
does; the object itself is synchronous and answers from the session alone. It is
the security boundary, and it is the reason organizations are safe where a raw
header resolver is not:

1. An API-key principal scopes the request to the key's own organization.
2. An unauthenticated request resolves to `None` — public, unscoped.
3. An explicit claim (the policy's header, else its path prefix) is honored only
   when the policy allows switching **and** the claim names one of the caller's
   own memberships. Otherwise the request is **refused**, never quietly
   downgraded to the caller's active organization.
   The built-in router's URLs are a claim too: `install_organizations` declares
   its prefix in `OrgPolicy.claim_paths`, so `GET /api/orgs/globex/members`
   acts in `globex` for a member of it with no header at all — a client
   managing several organizations addresses each by its URL. A header, when
   sent, wins (and the route refuses a slug that disagrees with it, 403); a
   URL naming an organization the caller is not in selects nothing and the
   route answers it with the same 404 whether it exists or not; the `switch`
   route beneath the prefix is not a claim.
4. With no claim, the session's active organization applies.
5. With no active organization, `require_org` decides between a denial and an
   unscoped public request — unless the path is one the policy exempts, which
   resolves to `None` so a user who belongs to nothing yet can reach the route
   that gives them an organization.

Properties worth stating plainly:

- **One dictionary lookup, and no database access.** The membership set is
  already in the session and is indexed by slug and by id when it is decoded, so
  resolution costs the same whether the caller belongs to two organizations or
  fifty. The one exception is a claim naming a membership the session's cap left
  out — see [Bounding the membership list](#bounding-the-membership-list).
- **Fail closed.** A refusal raises `TenantResolutionError`, which
  `TenantMiddleware` turns into a 403. There is no path that serves a request
  unscoped because resolution went wrong.
- **A change lands promptly without a per-request query.** Every membership or
  role change calls `invalidate_user_sessions`, which raises the user's auth
  epoch. Their next request — in this process and, with a shared session store,
  in every other one — finds the stamp its session carries out of date,
  re-materializes the session from the database, and is served under the set
  that is now true. Nobody is signed out for a change somebody else made. See
  [an authorization change, and ending a
  session](sessions.md#an-authorization-change-and-ending-a-session).

### Onboarding under `require_org`

`require_org=True` denies an authenticated request that resolves to no
organization, in the middleware, ahead of every route. Taken alone that is a
product with no way in: an invitee belongs to nothing, so the route that would
make them a member is denied too.

`exempt_paths` is the door. It is a tuple of request-path prefixes the denial
does not apply to; a request on one of them resolves to `None` — explicitly
public, **no organization** — instead of raising. The exemption declines to
deny; it grants nothing. An unscoped `TenantMixin` query on that request still
returns nothing under `TENANT_STRICT`, and a claim naming an organization the
caller is not a member of is refused on an exempt path exactly as anywhere else.

`install_organizations` adds the exemptions its own mounted routes need —
`{routes_prefix}/orgs/` (list and create) and `{routes_prefix}/invites/`
(accept) — building one effective policy at install time and wiring the
resolver, the service and the session enricher with it. The `OrgPolicy` object
you passed in is never modified, so a service that keeps its own policy around
reads back exactly what it wrote.

The org-first walkthrough, end to end:

```python
POLICY = OrgPolicy.preset(
    OrgShape.ORG_FIRST,
    # The pages this application needs open before a user has an organization.
    exempt_paths=("/onboarding", "/logout"),
)
orgs = install_organizations(app, policy=POLICY, routes_prefix="/api")
```

1. An administrator issues an invitation: `POST /api/orgs/acme/invites`.
2. The invitee signs up and logs in. They belong to nothing, so send them to
   `/onboarding` rather than the dashboard — the dashboard resolves no
   organization and is denied.
3. `/onboarding` is exempt, so it renders. It tells them to accept the token.
4. `POST /api/invites/accept` is exempt, so it is reachable. Accepting creates
   the membership and raises the user's auth epoch.
5. Their next request re-materializes the session they already had. It now
   carries the membership, every request resolves to their organization, and
   nothing else was ever open — no second login.

`services/org_saas` is this walkthrough as a running application.

### Registering straight into an organization

A portal that admits people at sign-up (a helpdesk's customers) creates the
account and the membership together. `register`'s `on_created(user, tx)` hook
runs inside the account's transaction; hand that handle to `add_member` as
`within=` and the membership is written in the same transaction, so a join the
organization refuses (seats, policy, permission) rolls the account back rather
than leaving one that was meant to be a member. `register(session=...)` then
signs the new account in to that organization with a session builder — the
same kind `sign_in(session=...)` takes — without verifying the password it was
created from a moment earlier:

```python
async def join(user, tx):
    await orgs.add_member(owner, org, user, roles=("customer",), within=tx)


result = await register(
    request,
    email,
    password,
    auth=auth,
    email=email,
    on_created=join,
    session=into_portal(org.slug, "customer"),
)
return result.apply(Response.redirect("/portal/"))
```

`services/hyperticket`'s customer registration is this, running.

### Guards

`register_org_requirements()` (run for you by the installer) attaches seven
requirements to `Require`, all evaluated against the organization resolved for
_this_ request:

| Requirement                        | Passes when                                                                                                           |
| ---------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `Require.org_member()`             | The caller belongs to the request's organization. Records the id in `ctx.metadata["org_id"]`.                         |
| `Require.org_role(role)`           | The caller holds `role` there — including in a membership claimed per request, whose roles ride along in the session. |
| `Require.org_permission(codename)` | The caller holds `codename` there.                                                                                    |
| `Require.entitlement(feature)`     | The organization's current plan grants `feature`. A 403 names the plan and the plans that do grant it (`Plans that include it: 'pro'.`), or says none does. |
| `Require.seat_available()`         | The organization's plan has room for one more active member.                                                          |
| `Require.session()`                | The caller is signed in with a session, not an API key — for every route that issues or rebuilds a session (switching, creating an organization, accepting an invitation, leaving, transferring ownership). |
| `Require.org_scope(scope)`         | An API-key caller's scopes grant `scope`; a session caller passes (a person is not scope-limited — their roles decide). |

The first three, `session` and `org_scope` do no database work at all. `Require.entitlement` reads the plan
from the per-process subscription snapshot, so it costs no query on the common
path — and after a thread's first answer for an organization, no shared read
either: each serving thread keeps its own copy of the answer, which expires with
the snapshot it came from, stops at the period's end exactly as the snapshot
does, and is dropped from every thread by every plan-cache drop
(`invalidate_plan_cache`, `subscription_changed`, a plan re-registered). A
canceled, lapsed or past-due subscription has already degraded to the default
plan, so a delinquent account loses its paid features here with no separate
check. `Require.seat_available` counts active memberships, which is one indexed
query on purpose — it guards the routes that add a member, and a cached seat
count is a seat sold twice. The framework's own
`POST /orgs/{slug}/members` carries it whenever the application declared plans,
so a full organization is refused on the guard path, counted and logged, before
the handler runs; the service checks the seat again in the transaction that
writes the membership, which is what makes the limit true under two concurrent
adds.

```python
@app.post("/api/support")
@guard(Require.org_member(), Require.entitlement("priority_support"))
async def open_ticket(request): ...


@app.post("/api/members")
@guard(Require.org_role("admin"), Require.seat_available())
async def add_member(request): ...
```

Declare them on the route rather than checking a plan inside a handler body: a
refusal on the guard path is counted in `hyperdjango_guard_denials_total`,
written to the security log and logged as a denial, and a bare
`raise HTTPException(403)` is none of those.

Two limits are deliberate and both fail closed: permissions are materialized for
the _active_ organization only, so a permission check against a per-request
claim denies unless the caller is a superuser (switch into the organization to
get them); and an API key acts as its creator narrowed by its scopes, so
`org_permission` passes a key only for a permission its creator holds in the
organization AND its scopes grant (`"*"`, or the permission named as a scope).
An organization-owned key has no creator and passes no permission check.

Which to reach for. The shipped services gate almost everything on
`Require.org_member()` and `Require.org_role("admin")`, because a role name is
the coarse answer most routes want. `Require.org_permission(codename)` is the
one that reaches the per-organization permission grants themselves, so it is
what a route should use when the question is "may this caller do _this_"
rather than "is this caller an admin" — and it is the only form that an
organization's own custom role can satisfy without being named `admin`.

**Reading the same answer in a handler.** When a handler needs the roles or a
permission rather than a yes/no gate — to render a page, to pass the roles to a
domain function, to decide what to show — it asks `request_org_roles(request)`
or `request_has_org_perm(request, codename)`. They are the guards' own
decisions (`role_outcome`, `permission_outcome` in `hyperdjango.orgs.acting`,
returning an `OrgOutcome` — granted, unauthenticated, no organization, not a
member, lacks it — which `Require.org_role` and `Require.org_permission` map to
their denials), so a handler and its guard can never answer differently. Never `request.user.org_roles`,
`.org_permissions`, `.has_org_perm()` or `.in_org_role()`: those read the
session's ACTIVE organization, and a request claimed into another membership
would be reported — and authorized — with the active one's rights.

---

## API keys

`OrgAPIKeyMixin` extends `SignedAPIKeyMixin` with the ownership answer: the key
belongs to an organization, records the member who created it, carries scopes
and a `last_used_at`. The platform ships the concrete model,
`hyperdjango.orgs.keys.OrgAPIKey`: table `hyper_org_api_keys`, signing keys
from `API_KEY_SECRETS` (else `SECRET_KEY`) bound to that table, display prefix
`ORG_API_KEY_PREFIX` (`sk_org_`), and a signed public id a revocation names
instead of the row id. It is its own module, imported only by an application
that wants organization keys, so importing `hyperdjango.orgs` never demands a
signing secret:

```python
from hyperdjango.orgs import install_organizations
from hyperdjango.orgs.keys import OrgAPIKey

orgs = install_organizations(app, policy=POLICY, api_key_model=OrgAPIKey)
```

An application that needs a table or prefix of its own declares the concrete
model itself, with its own `TokenConfig`:

```python
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.orgs import OrgAPIKeyMixin
from hyperdjango.signing import api_key_signing_keys


class OrgAPIKey(OrgAPIKeyMixin, TimestampMixin, Model):
    class Meta:
        table = "acme_org_api_keys"

    class TokenConfig:
        # Derived from API_KEY_SECRETS (else SECRET_KEY); refused by name in
        # production when missing or weak. Never a secret written in source.
        keys = api_key_signing_keys("acme_org_api_keys")
        key_display_prefix = "sk_acme_"

    id: int = Field(primary_key=True, auto=True)
```

Keys are minted by `OrgService.create_api_key` — the one key-minting authority,
used by the `POST /orgs/{slug}/keys` route as well — which checks
`apikey.create` inside the organization, provisions through the model's own
signer, records the minting in the organization's audit trail and fires
`api_key_created`. A page of the application's own mints and revokes through
the same two calls; calling the model's `generate()` directly skips all of it,
and under `services/` a gate refuses it (seeds included):

```python
key, raw_key = await orgs.create_api_key(actor, org, name="ci", scopes="read")
# raw_key exists exactly once; the row keeps only a hash
```

`apikey.create` is held by `owner`, `admin` and `member`, so every member can
set up their own integration. Drop it from `ORG_ROLE_PERMISSIONS[MEMBER_ROLE]`
before the first `ensure_org_roles` call to reserve key creation for admins.
`ensure_org_roles` is idempotent, so an existing deployment picks the new
permission up on its next run.

Revocation (`OrgService.revoke_api_key`, `DELETE /orgs/{slug}/keys/{key_id}`)
depends on whose key it is: a member revokes a key THEY created with
`apikey.create`; anybody else's key needs `apikey.manage`, which `owner` and
`admin` hold. Every member may set up an integration; not every member may take
down everybody's.

Pass it as `api_key_model=OrgAPIKey` and `OrgAPIKeyAuth` is installed for you,
before `TenantMiddleware` so the resolver sees the principal it establishes. A
request with no key passes straight through; a forged one is rejected by the
HMAC pre-check with no query at all; a key whose organization is deactivated is
a 403.

**A key never exceeds its creator.** A member's key acts as that member as they
stand NOW: on a verification miss the middleware reads the creator's membership
and their roles and permissions in the organization — one statement, the read a
login makes — and caches them with the key. A key whose creator is not an
ACTIVE member (suspended, removed) is refused with 403, and so is a member's key
whose creator's account was deleted (401): keys record `org_owned` at minting,
so a nulled creator is never mistaken for a key the organization itself was
issued. Suspension, reactivation, removal and every RBAC change drop the cached
authority at commit, so a demoted or suspended creator's keys follow them on the
next request. See [Signed API keys](signing.md#organization-owned-keys).

### Service accounts

A member's key acts as its creator. A SERVICE ACCOUNT is a key the
organization owns, acting as an organization role instead — the integration
that must outlive whoever set it up:

```python
key, raw = await orgs.create_api_key(
    admin, org, name="provisioner", scopes="orgs.members", service_role="admin"
)
```

Minting one needs `apikey.manage`, and the role must be one the minter could
grant a person — an organization role at or below their own rank — and never
`owner`: no machine owns an organization. The key has no creator
(`created_by_user_id=None`, `org_owned=True`) and records `service_role`. The
key middleware resolves that role's permissions in the organization (the
role's group and its ancestors; cached like a creator's authority and dropped
by every RBAC change), so the principal carries them as `org_permissions` and
`Require.org_permission` answers role ∩ scopes. The routes act as a
`ServiceActor(org_id, key_id, role, permissions)`: its own organization only,
its role's permissions only, never a superuser, an operator or an owner, and it
mints no keys, rotates none and defines no roles. Rows and audit entries it
writes name no user; the trail records it as `service:org<id>:key<id>`. An
organization-owned key minted without a role still acts as nobody (403 on the
management routes).

### Rotation

`OrgService.rotate_api_key(actor, org, key_id, overlap=timedelta(...),
expires_at=None)` (`POST /orgs/{slug}/keys/{key_id}/rotate`, body
`{"overlap_seconds": N}`) mints a successor with the old key's name, scopes and
owner (`rotated_from_id` names the old one) and returns its raw key once. The
old key is marked `superseded_at` and its `expires_at` brought forward to
`now + overlap` — never later than it already was — so deployments still
holding it keep working through the hand-over and it then stops by itself:
nothing to remember to revoke. `overlap=0` retires it at once; the overlap is
at most `MAX_ROTATION_OVERLAP` (30 days). Authorized like revoking the key; a
superseded key cannot be rotated again (rotate its successor), and the name
stays unique among the keys that are not superseded.

### Key verification is cached

A machine client calls with the same key over and over, so `OrgAPIKeyAuth`
memoizes what a verified key authorizes — key id, organization, creating user,
scopes, expiry, whether the organization is in service — for
`ORG_API_KEY_CACHE_TTL_SECONDS` seconds (default 5). A repeat call inside that window
costs zero queries; the first call of each window does exactly the work it
always did.

The cache never weakens a refusal:

| Fact                                  | When it takes effect                                                                                           |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| Forged signature                      | Immediately — the HMAC pre-check runs ahead of the cache, so a forgery reaches neither it nor the database     |
| Unknown key hash                      | Immediately — a refusal is never cached, so a newly issued key works at once                                   |
| Expiry                                | Immediately — `expires_at` is re-checked against the clock on every request, cached or not                     |
| `remove_member` / `revoke_for_member` | Immediately — drops the affected entries                                                                       |
| `OrgAPIKeyMixin.deactivate(key_id)`   | Immediately — drops that key's entry                                                                           |
| `set_org_active(...)`, `suspend_org(...)`, `unsuspend_org(...)` | Immediately, both ways — an organization's keys start failing when it leaves service and working when it returns |
| A revocation by some other process    | Within `ORG_API_KEY_CACHE_TTL_SECONDS`                                                                                 |

That last row is why the setting has a maximum of 300 seconds and why the
default is a few seconds rather than minutes. Setting it to `0` removes the row
entirely: nothing is cached, every call re-reads the key, and a revocation made
anywhere is in force on the very next request. That is the right setting for a
deployment that revokes keys during incidents and would rather pay one indexed
lookup per call than reason about a window.

Revoking
by a route none of the above covers — a bare `objects.filter(...).update(
is_active=False)`, say — leaves the cache serving the key for up to one TTL;
use `OrgAPIKeyMixin.deactivate()`, or call
`OrgAPIKeyAuth.invalidate(key_hash=..., org_id=..., user_id=...)` yourself.

`last_used_at` is still written at most once per key per minute, and a cache hit
does not read the row to decide: the entry carries the time of the last write.

The cache holds at most 4,096 keys, so a caller presenting thousands of
distinct keys cannot grow it without bound; eviction is recency-aware, so the
keys your machine clients actually use survive a flood of one-shot ones.

---

## Resource keys

An organization API key acts over the whole organization and travels as
`Authorization: Bearer` / `X-API-Key`. A **resource key**
(`hyperdjango.orgs.resource_keys`) is an organization-owned credential for ONE
thing the organization owns — a pager service's routing key, say — read from
where the caller sends it: a header of its own, a bearer token, the password of
HTTP Basic, or a field of the JSON body.

`KeyTransport(prefixes, header=, bearer=, basic=, json_field=)` says where,
and on which paths only (segment-anchored prefixes; a route elsewhere never
sees a resource key). The first one found wins, in that order: `header` (never
`Authorization` or `X-API-Key`, which the organization key owns), `bearer`
(`Authorization: Bearer` — on these paths a bearer token is the resource
key's: an organization key presented that way is refused as a forged resource
key), `basic` (the password of HTTP Basic), `json_field` (a top-level string
of a JSON body). HyperPager's ingest takes all four, so Grafana's bearer,
Alertmanager's Basic, Datadog's header and Events v2's `routing_key` each work
as the source sends them:

```python
from hyperdjango.orgs.resource_keys import (
    KeyTransport,
    ResourceKeyAuth,
    TenantSignedKeyMixin,
    request_resource_key_id,
    resource_key,
)


class IntegrationKey(TenantSignedKeyMixin, TimestampMixin, Model):
    class Meta:
        table = "app_integration_keys"

    class TokenConfig:
        key_display_prefix = "ik_"  # never the organization key's

    id: int = Field(primary_key=True, auto=True)
    service_id: int = Field(foreign_key=Service, on_delete="CASCADE", index=True)


INGEST = KeyTransport(
    prefixes=("/v2",),
    header="x-routing-key",
    bearer=True,
    basic=True,
    json_field="routing_key",
)
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    identities=(ResourceKeyAuth(model=IntegrationKey, transport=INGEST),),
    csrf_exempt_prefixes=frozenset(INGEST.prefixes),
)


@app.post("/v2/enqueue")
@guard(
    resource_key(IntegrationKey),
    Require.org_member(),
    Require.org_scope("events.write"),
)
async def enqueue(request, event: EventIn):
    key_id = request_resource_key_id(request, IntegrationKey)
    ...
```

- **Mint, rotate, revoke** inside the organization's context:
  `IntegrationKey.mint(by=user.id, scopes="events.write", service_id=..., db=db)`
  (the raw key is on the result, once); `rotate(key_id, overlap=timedelta(...))`
  keeps the replaced key working until the overlap ends (zero: at once);
  `revoke(key_id)`. Each drops the process's cached verifications when its
  write commits. An organization holds at most `max_active_per_tenant` live
  keys of a kind (`ResourceKeyLimit`, 409).
- **The principal** is the organization's: `OrgPrincipal(via=SERVICE,
  scopes=<the key's>, key_id, key_table)` — no roles. The resolver puts the
  request in the key's organization (a header claiming another is ignored),
  the meter counts it to the organization, the plan's rate tier applies.
- **No ambient authority.** `resource_key(Model)` admits only a request that
  presented a key of that model — not a session, whatever cookie it carried,
  not an organization key — so the transport's paths can be exempted from the
  CSRF double-submit safely: the token protects ambient credentials, and those
  paths accept none.
- Keys are signed with keys derived for the table from `API_KEY_SECRETS`
  (declaring `TokenConfig.keys` is refused); verifications are cached for
  `ORG_API_KEY_CACHE_TTL_SECONDS`; outcomes are counted in
  `hyperdjango_resource_key_auth_total{result}`.

## Usage and quotas

Three account shapes, built in one place — `hyperdjango.metering`, so a plain
application and an organization-aware one name an account identically:
`org_account(org_id)` → `org:7`, `member_account(user_id, org_id)` →
`user:11:org:7`, and `user_account(user_id)` → `user:11` for a user in no
organization. The first two are re-exported from `hyperdjango.orgs`.
`provision_org_account` and `provision_member_account` create them —
`OrgService` calls both, so accounts exist from the day the organization does —
and `deactivate_member_account` retires one without destroying its history.

A member account's parent is its organization's account. That single link is
what makes usage roll up: `org_usage(...)` sums the organization and every
member beneath it, `member_usage_breakdown(...)` splits the same total per
member, and a quota set on the organization account **binds every member's
requests** — as long as the middleware reading it is enforcing, which is what
`ORG_ENFORCE_QUOTAS` decides (see below). The breakdown lists the
organization's _active_ members;
`member_usage_breakdown(..., include_inactive=True)` — `?include_inactive=1` on
the usage route — adds the departed ones back for a historical report. Their
usage is in the `org_usage` total either way: what was spent was spent.

`GET /orgs/{slug}/usage` reports over `?start=`/`?end=` when given. Without a
`start` it reports the billing period — `period_window(period)` for the
`?period=` asked (monthly by default), or the period an `?end=` closes — the
same bucket a quota and `usage_report` read, never a trailing count of days
that would straddle two periods.

`resolve_account(request)` is the one resolution authority, used by the
installed metering middleware: an API-key principal meters against its creating
member inside that organization, a session user against their membership
account, any other authenticated user against their own, and an anonymous
request against nothing.

```python
from hyperdjango.orgs import org_account, org_usage

await engine.set_quota(
    org_account(org.id), "api", "calls", "monthly", 10_000, action="reject"
)
report = await org_usage(engine, org.id, "api", "calls", "monthly", start, end)
```

`ensure_org_meters(engine)` declares the meters this layer records and caps
against, `HTTP_REQUESTS_METER` among them. The installer's startup hook declares
them for a running server; a seed, a migration, a management command or a test
binds a plan without ever starting one, and a quota cannot be set on a meter
that does not exist — so those callers run it first:

```python
from hyperdjango.orgs.metering import ensure_org_meters

await engine.ensure_tables()
await ensure_org_meters(engine)
await orgs.set_plan(actor, org, "pro")
```

It is idempotent. Skipping it makes `set_plan` fail with an error naming it.

### The usage report

`usage_report(engine, org_id, meter, dimensions)` is the report an
organization-billed product shows — this period's total and each member's
share — in one call. It flushes this process's meter buffer first (usage is
recorded through the write-behind buffer, and the request asking for the report
is itself one of the events a straight read would leave out), reads over
`period_window(period)` — the UTC billing bucket, so the report counts exactly
what a quota on the same period counts — and averages a gauge dimension
(`default_agg="avg"`) instead of summing it. `member_dimensions=` chooses the
dimensions split per member (every counter by default); members carry their
usernames, from `hyperdjango.auth.user.usernames_for`.

The returned `OrgUsageReport` holds a metering `UsageReport` for the total and
one per `MemberUsage`. The organizations layer never prices anything, so
`to_json(cost=...)` takes the costing as a callable; a
`hyperdjango.pricing.PriceList` rates each report exactly:

```python
from hyperdjango.orgs import require_org_id, usage_report

report = await usage_report(engine, require_org_id(), LLM.name, LLM.dimensions)
return report.to_json(cost=lambda usage: PRICES.cost(usage).to_json())
```

`require_org_id()` is the id of the organization the request is scoped to, or a
403 — what a handler behind `Require.org_member()` names its organization by.

### Enforcement

Projecting a quota row and reading it are two halves, and only the second one
denies anything. The installer wires both: `install_organizations` builds its
`MeteringMiddleware` with `quota_enforced=True` unless `ORG_ENFORCE_QUOTAS` (or
the `enforce_quotas=` argument) says otherwise, so a `Limit` declaring
`Enforcement.REJECT` denies at the cap with a 429 carrying `Retry-After` — the
start of the next bucket — and a body naming the limit. A rejected request
records no usage.

A handler that knows the size of the work before doing it — the tokens of a
prompt, the bytes of an upload — makes the same decision itself with
`enforce_quota(engine, account_id, meter, dimension, amount=size)`. It raises
`QuotaExceeded`: 429 (or the `status=` it is given, 413 for a payload),
`Retry-After` equal to the seconds until the period's `PeriodWindow` ends, and
IETF `RateLimit-Policy` / `RateLimit` headers naming the capped dimension, its
limit, its unit and what is left. A `warn` cap lets the usage through and is
counted. The middleware's own refusal is the same `QuotaExceeded`.

Turning enforcement off while a plan declares a `REJECT` limit is refused at
install time, because that combination is the defect rather than a
configuration: the cap is visible in the database, the usage is exact, and
every request is served. The error names the offending limits and both ways
out — enforce them, or declare them `Enforcement.WARN`, which is what
unenforced actually means.

Watch `hyperdjango_quota_decisions_total{result}`. A series that is entirely
`allow` while a `REJECT` cap is declared says the enforcement half is not
wired; a rising `reject` says which ceiling is being hit.

See [Usage metering](metering.md#quotas-and-the-middleware).

---

## Plans, seats and entitlements

A `Plan` is declared in code and never stored: a name, a seat count,
`entitlements` (feature flags), `limits`, a `rate_tier` and `self_serve`. A
`PlanRegistry` holds them with one default. The organization's ledger of
`SubscriptionPeriod` rows is the only mutable part.

### Seats priced by role

By default every ACTIVE member occupies a seat. `Plan(seat_roles=frozenset({
"owner", "admin", "agent"}))` prices seats by role instead: only an active
member holding one of those roles inside the organization occupies one, so a
helpdesk pays for the agents it employs and not the customers it serves. Every
seat check counts that way, in SQL, under the organization's row lock: a join
or an unsuspend whose roles include no seat role takes no seat; granting a
seat role to an active member who held none (`set_roles`) takes one then, and
is refused with `SeatLimitError` (402) when the plan has none left; under
`invites_reserve_seats` only an invitation for a seat role reserves one.
`OrgService.seat_usage(org)` answers `SeatUsage(used, seats, available,
seat_roles)`, and `GET /orgs/{slug}/plan` reports `seats_used` and
`seat_roles` from it. `Require.seat_available()` counts every member when the
plan declares no seat roles; with seat roles it passes and leaves the decision
to the service, which knows the roles being granted.

### Who chooses a plan

Two parties choose plans, with two permissions:

- **The customer** chooses among the plans declared `self_serve=True` (the
  default) — `subscription.change`, held by the organization's `owner` and
  `billing` roles, through `OrgService.set_plan`, `create_org(plan=...)` and
  `PUT /orgs/{slug}/plan`. The route takes a plan name and nothing else.
- **The operator** — the platform's staff, the `hyper orgs` CLI, a billing
  adapter or webhook — sets everything else: a plan declared
  `self_serve=False` (an enterprise plan sold by contract), a seat override
  (`set_plan(..., seats=N)`; `0` is unlimited), and the subscription state
  (`set_subscription_state`). These need `subscription.admin`, which no
  organization role carries (`OPERATOR_PERMISSIONS`): a site superuser holds
  it, and an operator grants it site-wide to the account a billing adapter acts
  as. A grant of it inside an organization does not count.

**System actors.** A billing adapter, a scheduled job or the operator's command
line acts as itself, not as a borrowed person: `SystemActor(name,
permissions)` (`from hyperdjango.orgs import SystemActor`) holds operator
permissions only (an organization permission is refused at construction) and
is accepted wherever the service asks for one. `subscription.admin` is the
billing adapter's; `organization.operate` is the platform operator's and
administers any organization as a site superuser does. A system actor is a
member of nothing, performs no verb only a person performs, and is recorded in
the audit trail as `system:<name>` with no user id. `hyper orgs <verb> …
--actor system:<name>` acts as one holding both permissions.

```python
from hyperdjango.orgs import SystemActor
from hyperdjango.orgs.roles import PERM_SUBSCRIPTION_ADMIN

BILLING = SystemActor("stripe", frozenset({PERM_SUBSCRIPTION_ADMIN}))
await orgs.set_subscription_state(BILLING, org, SubscriptionState.PAST_DUE)
```

An operator creates an organization FOR a customer with
`create_org(operator, slug, name, owner=user)`: the named user becomes its
owner and member exactly as a self-serve creator would, and the audit row
names the operator. Naming an owner other than yourself needs
`organization.operate`.

Changing the plan never changes the state: a `PAST_DUE` organization that
picks another plan stays past due until the adapter says otherwise. Every plan,
seat and state write records a row in the RBAC audit trail (`set_plan`,
`set_subscription_state`) in the same transaction.

A `Limit` is a numeric cap with an `Enforcement` mode (`REJECT`, `WARN`,
`THROTTLE`, `SOFT`) and an optional `overage` flag. Metered limits (those naming
a meter and dimension) are projected onto the organization's meter account by
`set_plan`, and the installed metering middleware enforces them on every event,
hierarchically — see [Enforcement](#enforcement) for the one setting that
decides it. Non-metered limits — anything your application already knows the
current value of — are checked with
`check_limit(org_id, feature, current, registry)`, which takes the current
value from you because the layer cannot count your projects; seats with
`seats_available`. `current_plan(org_id, registry)` reads the organization's
plan from a per-process TTL snapshot, so the common path costs no query: 30
seconds, which is also the worst-case delay before a plan change made in one
process is seen by another, over at most 25,000 organizations.

```python
from hyperdjango.orgs import Enforcement, Limit, Plan, PlanRegistry, check_limit

plans = PlanRegistry()
plans.register(
    Plan(
        name="team",
        seats=10,
        entitlements=frozenset({"api", "sso"}),
        limits=(
            Limit("api_calls", 100_000, meter="api", dimension="calls"),
            Limit("projects", 50, enforcement=Enforcement.REJECT),
        ),
        rate_tier="team",
    ),
    default=True,
)

allowed, remaining, enforcement = await check_limit(org.id, "projects", current, plans)
```

### The subscription lifecycle

A subscription is a ledger, not a row: every binding of an organization to a
plan is a `SubscriptionPeriod` — plan, seats, a `SubscriptionState` state
(`ACTIVE`, `TRIALING`, `PAST_DUE`) and `[valid_from, valid_until)` — and what the
organization acts under is **the period holding now**. `ACTIVE` and `TRIALING`
entitle the organization to the plan the period names; a `PAST_DUE` period, or
no period at all, gives the registry's default plan, so losing a subscription
degrades to the free tier rather than to an error; the metered caps follow
when the period ends (below).

Nothing lasts forever by accident. A trial is a period with its end on it: at
that instant no period holds and the organization is on the default plan — no
job runs, no state flips, and every process stops serving it at the same
moment, because the cached snapshot carries the period's `valid_until`. A
`TRIALING` period with no end is refused (and the table's CHECK
`hyper_subscription_periods_trial_ends` refuses it from any writer).

Every write closes the period holding and opens the next at the same instant,
under the organization's ledger lock, so the history is one unbroken chain and
concurrent writers are ordered, never overlapping. The period that ended
records when, by whom (`ended_by`) and why (`reason`):

| Verb                                                              | Who                        | Does                                                                                                                                  |
| ----------------------------------------------------------------- | -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------- |
| `set_plan(actor, org, plan, seats=None, *, valid_until=...)`      | customer / operator        | A new period on `plan`. State and end carry over (a trial switched to another plan is the same trial); the operator may set the end   |
| `start_trial(actor, org, plan, *, length, seats=None)`            | operator                   | A `TRIALING` period ending `length` from now                                                                                          |
| `set_subscription_state(actor, org, state, *, valid_until=..., external_ref=None)` | operator  | A new period in `state`, same plan and seats; the end carries over unless given. Refused (LookupError) when nothing holds             |
| `cancel_subscription(actor, org, *, reason="", at=None)`          | operator                   | Closes the holding period; from then the default plan applies                                                                         |
| `subscription_history(actor, org)`                                | `subscription.change` / operator | The periods, newest first — what a charge run rates usage between                                                               |

That is the seam a payment adapter binds to — as a
[system actor](#who-chooses-a-plan) holding `subscription.admin`: a trial
converting, a charge failing into dunning, a recovery, a cancellation, and the
provider's own identifier in `external_ref`, which the framework stores and
never interprets. Every write projects its quotas **in the same transaction**
and fires `subscription_changed` (and drops the plan cache) **after it
commits**, so a binding that rolls back announces nothing and leaves no quota.

```python
from datetime import timedelta
from hyperdjango.orgs import SubscriptionState

await orgs.start_trial(BILLING, org, "pro", length=timedelta(days=14))
await orgs.set_subscription_state(
    BILLING, org, SubscriptionState.ACTIVE, valid_until=None
)
await orgs.set_subscription_state(
    BILLING, org, SubscriptionState.PAST_DUE, external_ref="sub_1234"
)
await orgs.cancel_subscription(BILLING, org, reason="customer canceled")
```

`current_subscription(org_id, db)` and `subscription_history(org_id, db)` read
the ledger without a service. `billable_holdings(org_id, *, start, end, db=None)`
reads what a recurring charge bills: the organization's `ACTIVE` periods
overlapping `[start, end)`, oldest first, as plain `Holding(label=plan, start,
end)` values. `TRIALING` and `PAST_DUE` periods bill nothing.
`billable_holdings_source(org_id)` is the same read as a `HoldingsSource` — a
callable `(start, end, db)` — which is what the billing close takes: it calls
it itself, on its own connection, after it holds the account's lock, so a
close that started before a plan change can never bill the plan the change
replaced over the change's own close. The billing close prorates a plan change
from them — see [Plan prices and proration](pricing.md#plan-prices-and-proration);
this package still carries no price.

A billing close usually runs as a `subscription_changed` receiver, after the
change committed. When it raises, **the change stands**: it is the entitlement
authority and already committed, and the bill is derived from it and
idempotent, so the next scheduled close reconciles it. The failure is not
silent — receivers that raised are counted in
`hyperdjango_org_subscription_receiver_failures_total` and logged at error with
their traceback, and the close itself in `hyperdjango_billing_closes_total`
(`result="refused"|"error"`). **Upgrading a database** that has the former
single-row `hyper_subscriptions` table: `ensure_org_tables()` / `hyper setup`
create `hyper_subscription_periods`; carry each old row into one open period
with the ORM (`await set_plan(row["org_id"], row["plan"], plans, engine=engine,
seats=row["seats"])` for every row of `SELECT org_id, plan, seats FROM
hyper_subscriptions`), then drop the old table — or rebuild with
`hyper setup --drop` where the data is disposable.

A period's metered caps end with it. Each quota row `set_plan` projects holds
the plan's cap until the period's `valid_until` and names the default plan's
cap for afterwards (`MeterQuota.next_limit_value` / `next_action`), so when a
trial runs out metering enforces the default plan's caps from that instant —
the same instant `current_plan` changes — with no job and no ledger read on a
quota check. `set_subscription_state` and `cancel_subscription` keep the caps
and move that boundary to the new end; a `PAST_DUE` period keeps the paid caps
until it ends, since dropping them would hand a delinquent account unlimited
usage.

`make_plan_tier_resolver(registry)` hands the rate limiter the organization's
`rate_tier`, so a subscription sets the organization's limits with no group
query. A plan that declares `rate_limit=RateLimit(max_requests, window)` beside
its `rate_tier` states the budget too, and
`TieredRateLimitMiddleware.from_plans(PLANS)` builds the limiter — tiers,
default and resolver — from the registry alone — see
[Rate limiting](ratelimit.md#organization-plan-tiers).

**Prices live nowhere in this package.** What a seat or an overage _costs_ is a
pricing concern: `hyperdjango.pricing` rates metering reports into charges, and
the dependency runs pricing → metering, never organizations → pricing.

---

## Lifecycle

An organization is **in service** when no event on its status timeline holds it
out. `Organization` and `Membership` carry
[`StatusTimelineMixin`](timeline.md): every change of service state is an event
with its start, its end, the actor and the reason — never a boolean that
remembers only the present.

| Category     | Statuses                         | Written by                                                    | Ended by                                    |
| ------------ | -------------------------------- | ------------------------------------------------------------- | ------------------------------------------- |
| `lifecycle`  | `deactivated`, `pending_deletion` | the owner: `set_org_active(False)`, `schedule_deletion`        | `set_org_active(True)`, `cancel_deletion`   |
| `suspension` | `suspended`                      | the operator: `suspend_org` (`organization.operate`)            | `unsuspend_org`                             |

Two categories because two parties switch an organization off, and one must
not undo the other: an owner reactivating does not lift the vendor's
suspension. Every such event is written in the service's transaction under the
organization's row lock, raises the policy generation once, drops the
organization's verified-key cache and fires `org_changed` after COMMIT. The
events never expire on their own — each ends by a write — so the fact every
reader materializes cannot go stale without a generation bump telling them.

Nothing reads the timeline per request. A session materializes only the
organizations in service (one extra statement at login), the key verifier asks
on a cache miss, and a write asks under its lock (`OrgInactiveError`, 409,
naming the status). `hyperdjango.orgs.out_of_service(db, ids)`,
`in_service(db, id)` and `lifecycle_statuses(db, id)` are the reads;
`in_service_sql("o.id")` is the same condition for SQL.

A member's suspension is an event on the membership's timeline
(`suspend_member(..., reason=)`), and `Membership.state` is its projection,
written in the same transaction — every roster, seat count and session read
filters on the column.

Routes: `POST /orgs/{slug}/deactivate` (owner, `{"reason": …}`; the response
carries the caller's rebuilt session), `POST
/orgs/{slug}/members/{user_id}/suspend` and `/unsuspend` (`{"reason": …}`),
and the first page of `GET /orgs/{slug}/audit` carries the organization's
service history (`lifecycle`). An organization out of service cannot be
claimed, so returning it is the operator's CLI or admin action.

### Renaming, and the old slug

`rename(actor, org, name=None, slug=None, reason="")` on `organization.change`
(`PATCH /orgs/{slug}` with `{"name", "slug", "reason"}`, `hyper orgs rename`).
A new slug is canonicalized and validated like a creation's and refused while
another organization holds it — as its slug or as a live alias. The old slug
becomes an `OrgSlugAlias` — an interval ledger keyed by slug — for
`ORG_SLUG_ALIAS_LIFETIME` (a year): nobody else may take it until it ends on
its date, and renaming back ends it early. Creation and rename take the slug's
`locked_key`, so two writers naming one slug are ordered.

A route under `/orgs/{slug}/` naming a slug no organization holds but a live
alias does answers the renamed organization's **members** with a redirect to the
same path under the canonical slug — `301` for a read, `308` for a write (the
method and body are replayed) — and everyone else with the same `404` an
unknown slug gets. The lookup happens only on that miss; the canonical path
reads nothing more. The rename raises the policy generation and drops the
organization's cached keys, so every session re-materializes with the new slug
and name, and `org_changed` fires with `action="renamed"`, `old_slug`,
`new_slug`. The doctor's `aliases` check counts the live aliases and fails on
one naming another organization's slug.

### Deletion with a grace period, and export

Deleting an organization is two steps with time between them:

1. `schedule_deletion(actor, org, grace=timedelta(days=30), reason="")` — an
   ACTIVE owner holding `organization.delete` (the owner role carries it), or
   an operator. It records a `pending_deletion` event carrying the purge
   instant and takes the organization out of service at once, returning a
   `DeletionSchedule(org_id, purge_after)`. An owner's grace is at least a day;
   an operator's may be zero. Scheduling again returns the schedule that holds.
2. `purge_due_organizations(actor)` — an operator (`organization.operate`; a
   scheduled job acting as `SystemActor("purger", ...)`, or
   `hyper orgs purge-deletions --actor system:purger --yes`). Each due
   organization is deleted in a transaction of its own.

Inside the grace the owner cancels (`cancel_deletion`) and exports
(`export_organization(actor, org)` → an async iterator of
`ExportChunk(model, rows)`). The purge sends `org_purging` **inside** its
transaction with `db` — connect a receiver there and delete your
`TenantMixin` rows on that `db`; a receiver that raises vetoes that one
organization's purge (rolled back, counted, retried next run). Then the RBAC
rows scoped to the organization go (`PermissionChecker.purge_tenant`), its and
its members' status events, and its row (memberships, invitations, subscription
periods and API keys cascade). Its meter accounts are deactivated, not deleted
(recorded usage is a billing record), and the audit trail keeps a `purge_org`
row. `org_purged` fires after COMMIT.

```python
from hyperdjango.orgs import (
    ExportChunk,
    jsonable_row,
    org_purging,
    register_org_exporter,
)


@org_purging.connect
async def delete_projects(sender, *, org_id, db, **kwargs):
    await Project.objects.using(db).unscoped().filter(org_id=org_id).delete()


async def export_projects(org_id, db):
    rows = await Project.objects.using(db).unscoped().filter(org_id=org_id).all()
    yield ExportChunk("project", tuple(jsonable_row(p.to_dict()) for p in rows))


register_org_exporter("projects", export_projects)  # async generator only
```

`org_exporters()` lists what is registered, by name.

The routes live outside the `/orgs/` claim path, because an organization
pending deletion cannot be claimed: `POST /org-deletions/{slug}` schedules
(default grace), `POST /org-deletions/{slug}/cancel` cancels, and
`GET /org-exports/{slug}` streams the export as newline-delimited JSON. Each is
authorized by the service against the database (an active owner of that
organization, or an operator), never by the session's claim. The doctor's
`deletions` check warns when an organization is more than a day past its
grace — the purge job is not running.

**Upgrading a database** that has the former `hyper_organizations.is_active`
column: the column is no longer read or written; carry each inactive row into
the timeline once (`await org.set_status("lifecycle", "deactivated",
reason="migrated", db=db)` for every row `WHERE NOT is_active`), then drop the
column.

## The write authority

Every mutation goes through `OrgService`, so policy, seats, signals, meter
accounts and session settlement cannot be bypassed. Each method runs in **one
transaction**, fires its signals **after commit**, and raises the auth epoch of
every user whose membership or roles changed, so each of their live sessions
re-materializes on its next request — in every process, because the epoch lives
in the shared session store.

```python
org = await orgs.create_org(founder, "acme", "Acme Inc")
await orgs.add_member(founder, org, teammate, roles=("admin",))
invite, raw_token = await orgs.invite(founder, org, "new@acme.test")
await orgs.accept_invite(newcomer, raw_token)
```

| Method                                                              | Requires                                                                           | Does                                                                                                                                                                             |
| ------------------------------------------------------------------- | ---------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `create_org(actor, slug, name)`                                     | `organization.create` globally under invite-only signup; nothing under open signup | Organization, owner membership and role, meter accounts, default subscription                                                                                                    |
| `add_member(actor, org, user, roles=...)`                           | `membership.add` in the organization; the rank ceiling                             | A user who is not a member is asked: returns an `OrgInvite` bound to their account (accepted with `accept_account_invite`). A superuser, an `organization.operate` account or a `direct_add` policy adds directly — never as the user's default. Refused when seats are exhausted or `SINGLE` is violated; an unknown user is `UnknownUserError` (404) |
| `remove_member(actor, org, user)`                                   | `membership.remove`; the member may not outrank the actor                          | Membership, role grants, meter account and that member's API keys in this organization; the last owner is refused                                                                |
| `leave(actor, org)`                                                 | nothing — it is your own membership                                                | Everything `remove_member` does, to the actor themselves; the last owner is refused, so they transfer first                                                                      |
| `set_roles(actor, org, user, roles)`                                | `membership.change_roles`; the rank ceiling, both for added and withdrawn roles    | Replaces the roles held _in this organization_ only                                                                                                                              |
| `suspend_member` / `unsuspend_member` (`reason=`)                  | `membership.remove` / `membership.add`; the member may not outrank the actor       | A suspension event on the membership's timeline (who, when, why; lifted by unsuspend) with `state` its projection                                                           |
| `set_default(user, org)`                                            | nothing — it is your own membership                                                | Moves the user's default membership                                                                                                                                              |
| `invite(actor, org, email, roles=...)`                              | `membership.add`; the invited role at or below the actor's rank                    | Returns `(invite, raw_token)`; only the token's hash is stored, and the token is signed; one live invitation per address (a second is refused, naming `resend_invite`); the domain is stored case-folded                                                                                          |
| `list_invites(actor, org, include_finished=False, limit=50, cursor=None)` | `membership.add`                                                              | A `KeysetPage` of the organization's invitations, newest first; live ones unless you ask for the finished ones. Never a token or a hash                                           |
| `revoke_invite(actor, org, invite_id)`                              | `membership.add`; the invited role at or below the actor's rank                    | Withdraws one invitation — the token stops working, the row is marked rather than deleted, `invite_revoked` fires                                                                |
| `resend_invite(actor, org, invite_id)`                              | `membership.add`; the invited role at or below the actor's rank                    | A fresh token for a live invitation to the same address; the previous token is dead, and the expiry restarts                                                                     |
| `accept_invite(user, raw_token)`                                    | a signed, unexpired, unused, un-withdrawn token addressed to that user's email     | Membership through the same path `add_member` uses                                                                                                                               |
| `accept_account_invite(user, invite_id)` / `pending_invites_for(user)` | the invitation names that account | Accept / list the account invitations `add_member` issued |
| `purge_invites(actor, older_than)` / `purge_api_keys(actor, older_than)` | `organization.operate` (operator) | Deletes invitations that ended (expired or withdrawn) and keys revoked more than `older_than` ago; one audit row with the count |
| `transfer_ownership(actor, org, to_user, from_user=None)`                           | an ACTIVE member holding `owner` granted inside this organization                  | Moves the owner role and `owner_user_id` in one transaction                                                                                                                      |
| `set_org_active(actor, org, active, *, reason=)`                  | an ACTIVE member holding `owner` granted inside this organization                  | The owner's kill switch: a `deactivated` event on the organization's timeline (or its end), one policy-generation bump so every live session re-materializes on its next request; asking for the state it is in does nothing |
| `suspend_org` / `unsuspend_org(actor, org, *, reason=)`           | `organization.operate` (operator, system actor)                                    | The operator's switch, a separate `suspension` category the owner's reactivation does not lift                                                                                   |
| `lifecycle_history(actor, org)`                                     | `organization.audit`                                                               | Every deactivation, suspension and scheduled deletion, newest first, with who and why                                                                                           |
| `schedule_deletion` / `cancel_deletion` / `export_organization`     | an ACTIVE owner (`organization.delete` to schedule), or an operator                | See [Deletion](#deletion-with-a-grace-period-and-export)                                                                                                                        |
| `purge_due_organizations(actor)` / `due_deletions()`                | `organization.operate` / nothing                                                   | Deletes the organizations whose grace ran out, each in its own transaction                                                                                                      |
| `switch(user_id, org_id)`                                           | an active membership                                                               | Returns a rebuilt session with that organization active                                                                                                                          |
| `create_api_key(actor, org, name=..., scopes="*", expires_at=None, within=None)` | `apikey.create` in the organization; scopes within `within` (the minting key's) | Mints a key through the key model's signer, fires `api_key_created`, returns `(key, raw_key)` — the raw key exists once                                                          |
| `set_plan(actor, org, plan_name, seats=None, *, valid_until=...)`   | `subscription.change` for a self-serve plan; `subscription.admin` for any other plan, any `seats` or an end | Opens a new subscription period and reprojects its metered limits in the same transaction                                                                                   |
| `start_trial` / `set_subscription_state` / `cancel_subscription`   | `subscription.admin` (operator; no organization role holds it)                     | A trial period with its end; a new period in another state; closing the holding period — see [the subscription lifecycle](#the-subscription-lifecycle)                          |
| `check_limit(org, feature, current)`                                | nothing — it is a read                                                             | `(allowed, remaining, enforcement)` for a non-metered cap, against the service's own registry                                                                                    |
| `update_settings(actor, org, patch=None, public_metadata=None)`     | `organization.change`                                                              | Shallow-merges `patch` into `Organization.settings` and `public_metadata` into `Organization.public_metadata`; a `None` value removes the key                                     |
| `organization_settings(actor, org)`                                 | an active member holding `organization.view` (every seeded role)                   | The row with both maps — the one read of the private `settings`                                                                                                                  |
| `public_profile(slug)`                                              | nothing — the application decides who sees it                                     | `OrgPublicProfile(id, slug, name, public_metadata)` for an active organization, else None; never `settings`, never a member                                                    |

**The roster.** `hyperdjango.orgs.roster` is the one implementation of "who is
in this organization", exposed on the service and at the package root:

| Read                                                                                      | Returns                                                                                                                                                                 |
| ----------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `OrgService.roster(org, state=, role=, search=, cursor=, limit=50, with_email=True)`    | a `KeysetPage` of `RosterEntry(user_id, username, email, display_name, state, is_default, joined_at, roles)`, keyset-ordered by user id, with `next_cursor`              |
| `OrgService.member_roles(org, user_ids)`                                                  | `{user_id: [role, ...]}` — the roles the organization conferred (site-wide grants subtracted by group)                                                                  |
| `OrgService.role_holders(org, role)`                                                      | the ACTIVE members holding `role` (template or organization-owned), a set of user ids                                                                                  |
| `OrgService.active_members(org, user_ids)`                                                | which of `user_ids` are ACTIVE members — what an application asks before naming a person in something the organization owns (one statement, ≤ `ROSTER_MAX_PAGE` ids)    |
| `roles_in(user, org_id)`                                                                  | the roles a session user (or key principal) holds inside one of their organizations — what a handler asks instead of reading the session                                |

Every listing of an organization — the roster, invitations, keys, the audit
trail — is a `hyperdjango.keyset` page: `?cursor=` (HTTP), `cursor=`
(service) or `--cursor` (CLI) takes the previous page's `next_cursor`, the
rows are under `results`, and `next_cursor` is null on the last page. A
cursor is signed over the listing and the organization
(`org_listing_scope`), so one minted on one organization's listing reads
another's from its first page instead of seeking into it.

Filters, the prefix search and the keyset are SQL, so a page costs the same
statements for an organization of four members and of forty thousand: the
page, its accounts, its role grants. Module-level `roster(db, org_id, ...)`,
`member_roles(db, ...)`, `role_holders(db, ...)` and `active_members(db, ...)`
serve code with no service at hand. An unknown role, an over-long search or
too many ids is `RosterQueryError` (400).

**The audit trail.** Every write above records one event in the platform's
activity trail (`hyperdjango.audit.ActivityEvent`), in its own transaction,
naming the actor (`actor_id`, the name it acted under in `actor_username` —
`system:billing` for a system actor, `service:org7:key3` for a service account
— and `via`) and naming the organization in the event's `tenant_kind` +
`tenant_id` columns (the organization kind and its id, indexed with the row
id), as do the role grants and revocations the permission checker writes for
it, and every event an application records with `record_activity` inside the
organization. So one organization's trail is an indexed range read:
`OrgService.audit_trail(actor, org, cursor=None, limit=50)` pages it newest
first under `organization.audit` (held by `owner` and `admin`), `GET
/orgs/{slug}/audit` serves it (scope `orgs.audit`), and `hyper orgs audit
<slug>` prints it. Each entry is `{id, verb, target_type, target_id,
actor_id, actor_username, via, outcome, detail, created_at}`; `target_id` is
the target's canonical key text (`"42"`). A caller of
`PermissionChecker.record_audit(verb, EntityRef(...), detail)` inside
`org_context(...)` lands in that organization's trail without naming it.

**Private settings and public metadata.** `settings` is the organization's own
configuration, readable by its members (`GET /orgs/{slug}/settings`).
`public_metadata` is a separate column for what an application may show people
who are NOT members — a logo URL, a tagline — served through
`OrgService.public_profile(slug)` on whatever page the application chooses to
expose it on. Both are held to the same declared constraints (printable keys,
JSON-representable values, `ORG_SETTINGS_MAX_BYTES`), and neither ever rides a
session: every membership read defers both columns.

**Delivering invitations.** An invitation's raw token is a bearer credential,
and without a delivery the only way out of the service is the return value —
which the routes hand to the inviting administrator. Configure a delivery and
the server sends it instead:

```python
from hyperdjango.orgs import InviteMessage, register_invite_delivery


async def mail_invite(message: InviteMessage) -> None:
    link = f"https://app.example/join?token={message.raw_token}"
    await send_mail(message.email, f"Join {message.org_name}", link)


register_invite_delivery("mail", mail_invite)  # async only; refused otherwise
orgs = install_organizations(app, invite_delivery="mail")  # or the callable itself
```

A delivery is an `InviteDelivery`: an `async` callable taking one
`InviteMessage`. Every invitation issued or resent — account invitations
included — is handed
to it AFTER its transaction commits (a rolled-back invitation is never sent),
and `invite`/`resend_invite` return `None` for the token: the route answers
`{"token": null, "delivered": true}`. A delivery that raises is logged and
counted (`hyperdjango_org_invites_total{result="delivery_failed"}`); the
invitation stands and a resend delivers it again. `InviteMessage` carries the
organization, the address or account, the role, the inviter's display name,
the expiry and the token — never log the token.

**Previewing, bulk, and the send limit.** `OrgService.preview_invite(token)`
(`POST /invites/preview`, public) answers `InvitePreview(org_slug, org_name,
inviter_name, role, expires_at, state)` for a signup page — the signature is
checked first, then one read, and nothing about the organization's members is
in it. `invite_many(actor, org, emails, roles=...)` (`POST
/orgs/{slug}/invites/bulk`) issues many addresses in one transaction, each in a
savepoint of its own, and returns one `InviteResult(email, invite, token,
error)` per address: a malformed, already-invited or over-the-limit address is
reported and rolls back alone. `ORG_INVITES_PER_HOUR` (default 100; `none` = no limit)
bounds the invitations — issues and resends — one organization sends in any
hour, counted from its audit trail under its row lock, so the count is exact
across processes; past it `InviteRateLimitError` answers 429.

An invitation that cannot be accepted says why with its status: `InviteError` is
400 (the token is not an invitation), `InviteConsumedError` is 410 (it was real
and is used, withdrawn or expired — ask for a new one), `InviteRecipientError`
is 403 (it is live but addressed to someone else). A seat refusal raises
`SeatLimitError`, which answers 402 with the seat count, because the only thing
that resolves it is capacity. A write that would leave an organization with no
owner raises `LastOwnerError`, 409: transfer first.

A value the organization's model refuses — a slug a DNS label cannot hold, a
name with a control or bidirectional-override character, a setting JSON cannot
represent, an expiry with no UTC offset — raises `OrgValidationError`, 400,
whose `field` names the input to fix; the constraints are declared once on the
model fields and the request serializers take their bounds from them. A write
that would grant access inside a deactivated organization (a member added, an
invitation issued or accepted, a key minted) raises `OrgInactiveError`, 409;
removals, suspensions and revocations still apply. A user id that names nobody
is `UnknownUserError`, 404. Every write that checks an invariant takes the
organization's row lock first, so two concurrent writes can never both pass a
check the other would fail. Invitation addresses are stored by
`invite_address()`: NFC, the local part as written, the domain case-folded.

**Invitation tokens are always signed.** The token an invitee receives is the
stored reference signed by a `TokenEngine`, so a forged or tampered one is
refused with no database read at all — the same guarantee the layer's API keys
give. `install_organizations` signs with the application's own `SessionAuth`
engine, or with one built from its session secret, so configuring the session
secret configures this too; pass `invite_engine=` to sign with a different key,
and `OrgService` built by hand falls back to `default_invite_engine()`, which
reads `SESSION_SIGNING_KEY`. There is no unsigned path.

Failures are typed and map to accurate HTTP statuses: `OrgPolicyError` (409) for
a rule the configured shape forbids, `OrgAuthorizationError` for a caller who
may not act, `SeatLimitError` when a plan's seats are taken, `LastOwnerError`
when the write would leave no owner, and `InviteError` for a token that is
unknown, used, withdrawn, expired or addressed elsewhere.

**`create_api_key` authorizes and mints in one transaction**, so a revocation
landing between the two cannot leave a working key behind, and the audit row is
written with it. `expires_at` is parsed and refused before anything is written
when it is not a timestamp, is already past, or reaches beyond
`ORG_API_KEY_MAX_LIFETIME_SECONDS` — an unreadable expiry used to mint a key that
answered 201 and then 401 on every request it was ever presented on.

`install_personal_org_hook(service)` (installed automatically when
`policy.personal_org` is set, and removable with
`uninstall_personal_org_hook`) creates a personal organization for each new
user.

A personal organization is a contract, not a label. `is_personal` is set by
the service only — the hook passes it; `POST /orgs/` refuses a body naming it
— and a personal organization has exactly one member, its owner: `add_member`,
`invite`/`invite_many` and `transfer_ownership` are refused with
`OrgPolicyError`. A user has at most one, held by the partial unique index
`idx_org_personal_owner` (`owner_user_id WHERE is_personal`). Work with others
happens in a team organization.

---

## Routes

`orgs_router(service, api_key_model=..., engine=...)` builds the JSON API the
installer mounts under `routes_prefix` (`/api` by default). Key routes are
registered only with an `api_key_model`, usage and plan routes only with an
engine.

| Route                                     | Method    | Guard                                                                                                   |
| ----------------------------------------- | --------- | ------------------------------------------------------------------------------------------------------- |
| `/orgs/`                                  | GET       | authenticated — reads the session's membership set                                                      |
| `/orgs/`                                  | POST      | session (never an API key), then signup policy                                                          |
| `/orgs/{slug}`                            | GET       | member                                                                                                  |
| `/orgs/{slug}`                            | PATCH     | `organization.change` — renames it (name, slug or both); the old slug redirects members for a year and the response re-issues the caller's session |
| `/orgs/{slug}/switch`                     | POST      | session (never an API key); member — rebuilds the session                                               |
| `/orgs/{slug}/settings`                   | GET, PATCH | member; reading needs `organization.view`, writing `organization.change` — `settings` and `public_metadata`, `null` removes a key |
| `/orgs/{slug}/members`                    | GET, POST | member; the roster with identity and roles, `?state=`, `?role=`, `?q=` (username prefix; email too for callers who may add members), `?cursor=` pages; adding requires `membership.add`, and a seat, checked on the guard path when plans are declared |
| `/orgs/{slug}/members/{user_id}`          | DELETE    | `membership.remove`                                                                                     |
| `/orgs/{slug}/members/{user_id}/suspend`  | POST      | `membership.remove`; `{"reason": …}`                                                                    |
| `/orgs/{slug}/members/{user_id}/unsuspend` | POST      | `membership.add` (takes a seat); `{"reason": …}`                                                        |
| `/orgs/{slug}/leave`                      | POST      | session (never an API key); member — ends your OWN membership and re-issues your session                |
| `/orgs/{slug}/members/{user_id}/roles`    | PATCH     | `membership.change_roles`                                                                               |
| `/orgs/{slug}/invites`                    | GET, POST | `membership.add`; `?include_finished=1` lists the ended ones; each names its `role`                     |
| `/orgs/{slug}/invites/{invite_id}`        | DELETE    | `membership.add` — withdraws it                                                                         |
| `/orgs/{slug}/invites/{invite_id}/resend` | POST      | `membership.add` — new token, same address                                                              |
| `/invites/accept`                         | POST      | session (never an API key)                                                                              |
| `/invites/preview`                        | POST      | public — the token in the body is the credential; organization, inviter, role, state                    |
| `/invites/pending`                        | GET       | session — the live invitations bound to the caller's account                                            |
| `/invites/{invite_id}/accept`             | POST      | session — accepts an invitation bound to the caller's account (no token); re-issues the session         |
| `/orgs/{slug}/invites/bulk`               | POST      | `membership.add` — many addresses, one outcome each                                                     |
| `/orgs/{slug}/transfer`                   | POST      | session (never an API key); owner — re-issues the actor's session                                       |
| `/orgs/{slug}/deactivate`                 | POST      | session; owner — takes it out of service, `{"reason": …}`; re-issues the caller's session               |
| `/org-deletions/{slug}`                   | POST      | session; an active owner holding `organization.delete`, or an operator — schedules deletion after the grace |
| `/org-deletions/{slug}/cancel`            | POST      | session; an active owner or an operator — cancels a scheduled deletion                                  |
| `/org-exports/{slug}`                     | GET       | session; an active owner or an operator — the export as newline-delimited JSON                          |
| `/orgs/{slug}/audit`                      | GET       | `organization.audit` (owner, admin) — the trail newest first, `?cursor=` pages                          |
| `/orgs/{slug}/roles`                      | GET, POST | member reads the catalog; defining a role needs `organization.change`, a rank below yours, your permissions |
| `/orgs/{slug}/roles/{name}`               | PATCH, DELETE | `organization.change` — the organization's own roles only; a held role is not deleted              |
| `/orgs/{slug}/keys`                       | GET, POST | member; live keys with `expires_at`, `?include_revoked=1` adds revoked ones; creation scoped to caller   |
| `/orgs/{slug}/keys/{key_id}`              | DELETE    | member; `apikey.create` for your own key, `apikey.manage` for anyone else's                             |
| `/orgs/{slug}/keys/{key_id}/rotate`       | POST      | as revoking it; a successor with the same name, scopes and owner, the old key valid for `overlap_seconds` |
| `/orgs/{slug}/usage`                      | GET       | member                                                                                                  |
| `/orgs/{slug}/plan`                       | GET, PUT  | member; changing requires `subscription.change` and a self-serve plan — no seats, no state              |

**Key scopes.** Every organization route declares the scope an API key needs
to call it, with `Require.org_scope(scope)`; a session caller passes, and a key
acting outside its scopes is a 403 with the unified error body. The vocabulary
is `ORG_SCOPES` in `hyperdjango.orgs.guard`:

| Scope           | Routes                                                                    |
| --------------- | ------------------------------------------------------------------------- |
| `orgs.read`     | `GET /orgs/`, `/orgs/{slug}`, `/members`, `/usage`, `/plan`               |
| `orgs.members`  | adding, removing and re-roling members; every `/invites` route            |
| `orgs.keys`     | every `/keys` route                                                       |
| `orgs.billing`  | `PUT /orgs/{slug}/plan`                                                   |
| `orgs.settings` | `GET` and `PATCH /orgs/{slug}/settings`                                   |
| `orgs.audit`    | `GET /orgs/{slug}/audit`                                                  |
| (none)          | switch, create, accept, leave, transfer — sessions only, never a key      |

A scope is written `<area>.<verb>` — the form a permission takes — on every
surface of the platform: the organization routes' scopes above, a service's
own (`pager.schedules.write`, `hyperticket.tickets.write`) and a user key's
(`jobs.view`). `hyperdjango.identity.check_scope_name` holds the rule where a
scope is declared or minted: `Require.org_scope`, `OrgService.create_api_key`
and a resource key's `mint` refuse a name that separates its parts with `:`
(the mint as a 400 naming `scopes`).

`"*"` grants every scope. A key never mints a key wider than itself:
`POST /orgs/{slug}/keys` from a key passes that key's scopes to
`OrgService.create_api_key(..., within=...)`, which refuses anything outside
them (and `"*"` unless the key holds `"*"`), so a narrow key cannot produce an
unrestricted one that outlives its own revocation. A key's scopes narrow what
its creator may do; they never widen it (see [API keys](#api-keys)).

Every route that issues or rebuilds a session declares `Require.session()`,
which refuses a request that presented an API key (403): a key is an
integration credential bounded to one organization and its scopes, and the
session it would buy is its creator's whole identity — every organization they
belong to, surviving the key's revocation. Use it on any route of your own that
logs somebody in.

Mount them elsewhere, or skip them with `mount_routes=False` and write your own
against `OrgService` — the routes are a convenience, the service is the
authority.

## Admin

Pass `admin=<your admin site>` and `register_org_admin` registers the
organization models on it — `Membership` and `SubscriptionPeriod` alongside
`Organization`, the invites, the API-key model when you gave one — together with
the organization switcher, which posts to the switch route under the prefix the
routes were mounted at and appears in the sidebar as **Switch organization**
(through [`add_nav_link`](admin.md#extra-navigation-links)).

The switcher is offered only when there is a route for it to post to. With
`mount_routes=False` there is none unless the application wrote one, so it is
not registered and the admin gets the organization tables without it — a button
that 404s is worse than no button. An application that wrote its own switch
route says where with `switch_url_prefix=`, and gets the switcher back:

```python
install_organizations(
    app, admin=admin, mount_routes=False, switch_url_prefix="/account"
)
```

`describe_organizations(app).switcher` reports which of the two happened.

These pages are inherently cross-organization, and there is nothing to opt out
of: the admin scopes list and row queries through `inject_tenant_condition`,
which applies only to `TenantMixin` models, and none of the organization tables
is one — an `Organization` _is_ the tenant, and `Membership`, `OrgInvite` and
`SubscriptionPeriod` carry a plain `org_id` column. So no `.unscoped()` is written
here. `.unscoped()` remains what your own `TenantMixin` models need when a
staff view has to span organizations.

The bulk actions this layer adds go through `OrgService`, so a click obeys
exactly what a request obeys: deactivating organizations authorizes the
administrator as an owner of each one, raises the policy generation once and
fires `org_changed`, reporting any organization it refused rather than aborting
the selection. Each writes an admin audit row per row it actually changed, and
only on success, so a refusal reported back in the message leaves no record
saying it happened.

**Roles are visible and changeable.** The `Membership` changelist carries a
`roles` column and an **Organization** filter: pick one and the column shows
what each member holds inside it, read for the whole roster in two statements.
Unfiltered it says `filter by organization` rather than reading every role
grant in the deployment to fill one page. Four actions — grant and revoke
`owner`, grant and revoke `admin` — go through `OrgService.set_roles`, so
de-escalating an account mid-incident keeps last-owner protection, drops that
member's live sessions and writes the audit line. They read each membership's
current roles first and change only the one named, because `set_roles` replaces
the whole set.

**Organization roles** in the sidebar answers "who is an owner of this
organization": pick an organization and it lists every member with the roles
granted inside it, owners first. It reads the role grants, not
`Organization.owner_user_id` — that column is denormalized and the service
authorizes ownership by the role — and says so plainly when the two disagree.

`OrgInvite` gains a `state` column (pending, accepted, revoked, expired) and a
**Withdraw selected invitations** action routed through
`OrgService.revoke_invite`, so a mis-sent invitation is withdrawn with a trail
instead of deleted with none.

`Organization.settings` is shown and never written by the admin form: the
column is a JSON object and a generic text input would store the browser's
string (or, rendered readonly, a NULL) over every key the application had put
there. Writes go through `PATCH /orgs/{slug}/settings`.

**Every organization table is read-only to the generic admin.** They are
registered with [`read_only=True`](admin.md#read-only-models): the add form,
the change form, the per-row delete, list-editable saves and `Delete selected`
all answer 405 for every user, superusers included, and leave the rows as they
were. Those forms write a table the way they write any table, which for these
tables is not a write at all — an organization added that way would keep its
slug as typed and have no owner, membership, subscription or meter account,
and a subscription edited that way would change plan and seats without
projecting the plan's quotas, announcing `subscription_changed`, dropping the
cached plan or leaving an audit line. Every write the admin offers goes through
`OrgService` and records itself in the admin audit log:

- **Create organization** (sidebar, `/admin/organizations/create/`) calls
  `OrgService.create_org` with the signed-in administrator as the owner: the
  slug is normalized and checked, and the membership, owner role, meter
  accounts, subscription (on the plan picked, or the default) and RBAC audit
  line are written in the one transaction. A refused creation (a taken slug,
  invite-only signup without `organization.create`, the `SINGLE` rule) is
  reported with nothing written.
- The subscription-period changelist (every period, the history included)
  offers **Put on plan '…'** for each plan the registry declared when the admin
  was registered, **Mark subscription active / past_due** and **Cancel
  subscription**, each acting on the selected period's organization through
  `OrgService.set_plan`, `set_subscription_state` and `cancel_subscription`.
- Deactivate/reactivate organizations, suspend/unsuspend members, the four
  role actions, withdrawing invitations and revoking keys, as described above.

Deleting goes through the service too: **Schedule deletion** (default grace)
and **Cancel the scheduled deletion** actions on the organization changelist.

Call it directly when your admin site is built after the application:

```python
from hyperdjango.orgs import register_org_admin

register_org_admin(
    admin, service=orgs, api_key_model=OrgAPIKey, switch_url_prefix="/api"
)
```

---

## Signals

Every signal fires **after** the transaction that caused it commits, with the
organization id as `sender`, and dispatch is robust: a receiver that raises is
logged, never propagated into a committed write. Every one of them is imported
from `hyperdjango.orgs` itself.

| Signal                  | Fires when                                                                           | kwargs                                                               |
| ----------------------- | ------------------------------------------------------------------------------------ | -------------------------------------------------------------------- |
| `org_created`           | An organization is created                                                           | `org_id`, `org`, `actor_user_id`, `personal`                         |
| `membership_changed`    | A membership is added, removed, re-roled, suspended, unsuspended or made default    | `org_id`, `user_id`, `action`, `roles`, `actor_user_id`              |
| `invite_created`        | An invitation is issued (never carrying the raw token)                               | `org_id`, `invite`, `email`, `roles`, `actor_user_id`                |
| `api_key_created`       | An API key is minted (never carrying the raw key)                                    | `org_id`, `api_key`, `name`, `scopes`, `actor_user_id`               |
| `api_key_revoked`       | A key is revoked, one at a time or with a departing member                           | `org_id`, `key_id`, `key_prefix`, `count`, `actor_user_id`, `reason` |
| `invite_accepted`       | An invitation is accepted and the membership exists                                  | `org_id`, `user_id`, `invite`, `roles`                               |
| `invite_revoked`        | An invitation is withdrawn before anyone accepted it                                 | `org_id`, `invite`, `email`, `actor_user_id`                         |
| `org_changed`           | An organization's own state changes — `action` is `"deactivated"`, `"reactivated"`, `"suspended"`, `"unsuspended"`, `"deletion_scheduled"`, `"deletion_canceled"`, `"settings_changed"` or `"renamed"` | `org_id`, `org`, `actor_user_id`, `action`; `"settings_changed"` adds `keys` and `public_keys` (the names written), `"renamed"` adds `old_slug` and `new_slug` |
| `ownership_transferred` | An organization's owner changes                                                      | `org_id`, `from_user_id`, `to_user_id`                               |
| `org_purging`           | A due organization is being deleted — INSIDE the purge transaction; fail-fast (a raise vetoes it) | `org_id`, `org`, `db`                                     |
| `org_purged`            | An organization was deleted after its grace (after COMMIT)                           | `org_id`, `slug`, `actor_user_id`                                    |
| `org_switched`          | A session's active organization changes                                              | `org_id`, `user_id`, `previous_org_id`                               |
| `subscription_changed`  | A subscription period is opened or closed (after COMMIT); drops the plan cache       | `org_id`, `plan` (None on a state move or cancellation), `subscription` (the period) |

```python
from hyperdjango.orgs import org_created


@org_created.connect
async def seed_workspace(sender, **kwargs):
    await Workspace.objects.create(org_id=kwargs["org_id"])
```

---

## What an operator can see

### What the installation wired

`install_organizations` returns the write authority, because that is what
callers go on to use. What it WIRED is a separate question, and it answers that
two ways.

It logs one line at install, through the platform logger:

```
organizations installed: policy=multi/open, middleware=OrgAPIKeyAuth+TenantMiddleware+MeteringMiddleware,
routes=11@/api, admin=with switcher, readiness=organizations, plans=yes, metering=enforcing
```

And `describe_organizations(app)` returns the same record as a frozen
`OrgInstallation`: the EFFECTIVE `policy` (the application's, plus the
onboarding exemptions the mounted routes need — not the object the application
holds), the `middleware` class names in request order, `routes_prefix` and
`routes_mounted`, `admin` and `switcher`, the `health_check` component name,
and the `plans` / `metered` / `quota_enforcement` / `personal_org` flags.
`hyper routes` shows the routes; this is the rest, and it is what an operator
compares between two environments instead of reading the source.

```python
from hyperdjango.orgs import describe_organizations

wired = describe_organizations(app)
assert wired.quota_enforcement  # a metered cap really refuses
```

Every organization mutation records an event in the activity trail
(`hyper_activity_events`, read with `hyperdjango.audit.activity()`, or per
organization with `OrgService.audit_trail`) inside the same transaction as the
write, naming the actor. The `verb` column says what: `create_org`, `rename_org`,
`update_settings`, `set_org_active`, `suspend_org`/`unsuspend_org`,
`schedule_deletion`, `cancel_deletion`, `purge_org`, `transfer_ownership`;
`add_member`, `accept_invite`, `remove_member`, `leave_org`, `suspend_member`,
`unsuspend_member`, `set_default`; `invite`, `revoke_invite`,
`resend_invite`, `purge_invites`; `create_api_key`, `rotate_api_key`,
`revoke_api_key`, `purge_api_keys`; `create_role`, `update_role`,
`delete_role`, `ensure_org_roles`; `set_plan` and `set_subscription_state` —
alongside the `grant_role` and `revoke_role` rows the role writes produce.

The layer registers these Prometheus series (zero cost while
`TELEMETRY_ENABLED` is off):

| Series                                    | Labels                                                                                                                    | Says                                                                                           |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- |
| `hyperdjango_org_api_key_auth_total`      | `result` = `ok\|forged\|unknown\|revoked\|expired\|org_inactive`                                                          | Why a machine caller was accepted or refused                                                   |
| `hyperdjango_org_resolver_total`          | `result` = `api_key\|anonymous\|active\|claim_allowed\|claim_denied\|switch_disabled\|empty_claim\|no_membership\|no_org` | How each request was scoped; `claim_denied` is a caller naming an organization they are not in |
| `hyperdjango_org_membership_writes_total` | `action` = `added\|removed\|roles_changed\|suspended\|unsuspended\|default_changed\|ownership_transferred`                | Membership churn                                                                               |
| `hyperdjango_org_seat_rejections_total`   | —                                                                                                                         | A plan's seat limit biting                                                                     |
| `hyperdjango_org_invites_total`           | `result` = `created\|delivered\|delivery_failed\|rate_limited\|accepted\|resent\|revoked\|invalid\|used\|withdrawn\|expired\|wrong_email` | Invitations issued, delivered, accepted, withdrawn by an administrator (`revoked`), resent, and why the rest failed — `withdrawn` is an acceptance refused because the invitation had been withdrawn |
| `hyperdjango_org_lifecycle_total`         | `action` = `created\|deactivated\|reactivated\|suspended\|unsuspended`                                                  | Organizations coming into existence, going out of service and returning to it                  |
| `hyperdjango_org_subscription_receiver_failures_total` | —                                                                                                            | `subscription_changed` receivers that raised after a subscription write committed — a plan change whose bill was refused or failed. The change stands |
| `hyperdjango_interval_conflicts_total`    | `ledger` = the interval ledger's table                                                                                    | Writes refused because the key already holds an interval there (a 409 at the boundary) — a slug another organization holds, an overlapping period |

Three more are core's, and an installed layer is what moves them:

| Series                                                                                                                                                    | Labels                                           | Says                                                                                                                                                                                                                                          |
| --------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `hyperdjango_quota_decisions_total`                                                                                                                       | `result` = `allow\|reject\|warn\|throttle\|soft` | Whether a declared cap is actually binding. All-`allow` while a `REJECT` limit is declared means the enforcement half is not wired                                                                                                            |
| `hyperdjango_meter_events_buffered_total`, `_flushed_total`, `_aggregates_written_total`, `_flush_failures_total`, `hyperdjango_meter_backpressure_total` | —                                                | The write-behind buffer: what came in, what reached the database, how far the coalescing got (`flushed` far above `aggregates_written` is it working), what failed and stayed buffered, and how often a caller had to flush inline at the cap |
| `hyperdjango_admin_actions_total`                                                                                                                         | `model`, `action` = `add\|change\|delete`        | Administrator writes, including every row an organization bulk action changed                                                                                                                                                                 |

A request scoped to an organization carries `org.id` on its trace span, and a
refused cross-organization claim adds an `org.claim_denied` span event, so a
trace store can be filtered by tenant.

### Readiness

`install_organizations` registers an `organizations` component with the
application's readiness probe, so `app.mount_health()` answers for the layer
too. It is the check for the shape a failed startup hook leaves behind: the
four tables exist, the four role templates are seeded, the plan registry is
bound when plans were configured, and the layer's meter is declared when a
meter engine was given. Any of those missing and `/ready` answers 503 with
`{"checks": {"organizations": "unhealthy"}}` — a worker that cannot write a
membership stays out of rotation instead of taking traffic and failing it.

Liveness (`/health`) is untouched: a process with a half-built layer is not a
process to restart.

### `hyper doctor --category orgs`

The checks below read the deployment's own facts rather than its intentions.
They SKIP with the reason when the database has no organization tables, so
`hyper doctor` stays quiet on an application that never installed the layer.

Every row-level question costs the same however large the deployment is. All
the totals are one statement — a `count(*)` per question — and a question
whose total is not zero reads a sample of at most ten rows; the check reports
the full count beside the sample (`… and N more`) and in its metric value. A
clean deployment costs a fixed handful of statements (eleven, with one key table); each kind of problem adds one bounded read.
Every catalog read is scoped to `current_schema()`.

| Check               | Reports                                                                                                                                                                                                                                                                                                                                                                                                             |
| ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tables`            | The four tables, and EVERY index the models declare — the named ones by name, the inline UNIQUE constraints (`slug`, `token_hash`, the subscription's `org_id`, `(user_id, org_id)`) by column set. The expected set is derived from the models by the rule `hyper setup` uses, so an index a model gains is checked without the doctor changing. When `idx_membership_default` is absent it also counts the users already holding two defaults |
| `api_keys`          | Every organization API-key table in the schema, found from the catalog (a `key_hash` column and a foreign key to the organizations table), since the doctor never loads the application: the indexes the key mixin declares, and keys past `expires_at` still marked active. SKIPs when there is no key table                                                                                                      |
| `role_templates`    | The four seeded roles and the permissions each declares. Fix: `hyper orgs ensure-roles`                                                                                                                                                                                                                                                                                                                             |
| `states`            | Membership and subscription rows whose `state` is outside its enum. Such a row cannot be loaded as a model, so every roster, login and service write that meets it fails — including the service call that would repair it                                                                                                                                                                                         |
| `orphaned`          | Memberships naming an organization or user row that is gone                                                                                                                                                                                                                                                                                                                                                         |
| `owners`            | Active organizations with no active owner: nobody can transfer them, change their plan or deactivate them. Fix: `hyper orgs transfer <slug> <member> --actor <superuser>`                                                                                                                                                                                                                                           |
| `owner_column`      | Organizations whose `owner_user_id` names someone who is not an active owner while an owner exists — moving the owner role with `set-roles` leaves the column behind. Fix: `hyper orgs transfer <slug> <owner> --actor <superuser>`                                                                                                                                                                                 |
| `grants`            | Active memberships holding no role at all in their own organization. Role grants are rows naming the global role-template group, and that foreign key cascades: deleting a template strips every organization's grants at once, and re-seeding the templates puts the groups back and not the grants. A member in that state passes `Require.org_member` and is refused by every role and permission check after it |
| `seats`             | Subscriptions whose seat count is below the organization's active membership count — the seat gate only refuses the NEXT join                                                                                                                                                                                                                                                                                       |
| `trials`            | Trial periods with no end (a trial past its end entitles nothing by construction; one with none would entitle forever — the table's CHECK refuses it, so these predate it). Fix: `hyper orgs subscription-state <slug> trialing --until <instant> --actor <superuser>` or `cancel-subscription <slug>` |
| `deletions`         | Organizations past their deletion grace by more than a day — nothing purged them. WARN; they stay out of service until `hyper orgs purge-deletions --actor system:purger --yes` (or the scheduled purge job) runs |
| `aliases`           | Renamed slugs still redirecting, and FAILs any alias naming another organization's live slug — written around `OrgService.rename`, which locks the slug; a request for it reaches the holder and the renamed organization's members are no longer redirected |
| `invites`           | How many invitations expired without being accepted or withdrawn. PASS with the count; WARN above 1,000, when the table is only growing. See them with `hyper orgs purge-invites`                                                                                                                                                                                                                                  |
| `plans`             | Subscriptions naming a plan the registry does not declare, and metered caps naming a meter nothing declared. SKIPs when no registry is bound: `hyper doctor` does not load the application                                                                                                                                                                                                                          |
| `quota_enforcement` | A `REJECT` cap declared while `ORG_ENFORCE_QUOTAS` is off                                                                                                                                                                                                                                                                                                                                                           |
| `app_quotas`        | Quotas the application set on an organization for a meter, dimension and period (`QuotaSource.APP`), which outrank the plan's cap and which no plan binding rewrites — listed so an upgrade that appears not to "take" for one meter is visible |
| `api_key_ttl`       | How long a key revoked by another process keeps authenticating here                                                                                                                                                                                                                                                                                                                                                 |
| `policy`            | Whether the `ORG_*` settings build a policy at all, and whether the combination is one that works                                                                                                                                                                                                                                                                                                                   |

### `hyper orgs`

The operator surface for the moments the admin site is not available — it is
what broke, or there is no browser. Every mutation goes through `OrgService`,
so the seat check, the last-owner refusal, the API-key revocation, the session
invalidation and the audit line all happen exactly as they do from the admin.

```bash
hyper orgs list                                          # the first 100 organizations
hyper orgs list --json                                   # the same, machine-readable
hyper orgs list --limit 50 --cursor <next_cursor>       # the next page
hyper orgs show acme                                     # roster, roles, plan, seats
hyper orgs audit acme --actor admin --json               # the organization's audit trail, newest first
hyper orgs audit acme --actor admin --cursor <next_cursor>  # the next (older) page
hyper orgs set-plan acme pro --actor admin --app app:app
hyper orgs set-roles acme alice owner,billing --actor admin
hyper orgs transfer acme alice --actor admin             # alice owns it; owner_user_id follows
hyper orgs members suspend acme bob --actor admin        # kept, grants nothing
hyper orgs members unsuspend acme bob --actor admin      # takes a seat again
hyper orgs members remove acme bob --actor admin         # with their roles and the keys they made
hyper orgs subscription-state acme past_due --actor admin --reason "card declined"
hyper orgs subscription-state acme active --actor admin --until open
hyper orgs start-trial acme pro --actor system:billing --days 14
hyper orgs cancel-subscription acme --actor system:billing --reason churned
hyper orgs ensure-roles                                  # seed the role templates (idempotent)
hyper orgs deactivate acme --actor admin --reason "closing"   # the owner's kill switch (asks first)
hyper orgs suspend acme --actor system:billing --reason "unpaid"  # the operator's
hyper orgs unsuspend acme --actor system:billing
hyper orgs schedule-deletion acme --actor admin --grace-days 30 --reason "closing"
hyper orgs cancel-deletion acme --actor admin
hyper orgs purge-deletions --dry-run                     # which are due
hyper orgs purge-deletions --actor system:purger --yes   # delete them
hyper orgs export acme --actor admin > acme.ndjson
hyper orgs reactivate acme --actor admin
hyper orgs invites list acme --actor admin               # who was invited, and whether the link works
hyper orgs invites list acme --actor admin --include-finished
hyper orgs invites revoke acme 7 --actor admin           # the token stops working
hyper orgs purge-invites --older-than-days 30 --dry-run  # count finished invitations
hyper orgs keys list acme --actor admin --app app:app    # which integrations authenticate
hyper orgs keys list acme --actor admin --app app:app --include-revoked
hyper orgs keys revoke acme 12 --actor admin --app app:app
hyper orgs purge-keys --app app:app --older-than-days 0 --dry-run  # count expired keys still marked active
hyper orgs purge-keys --actor admin --app app:app --older-than-days 0 --yes
```

The verbs are `@command`s (`hyperdjango.orgs.commands`, the platform's
command framework, as `hyper jobs` is); `hyper orgs` lists them and `hyper
orgs <verb> --help` prints one's options. Every option follows the verb
(`--actor`, `--app`, `--database`, `--limit`, `--cursor` as much as
`--json`): each verb declares the options it reads, the group declares none,
and `hyper orgs --actor admin list` is refused (exit 2).

A verb that deletes or takes an organization out of service (`purge-*`,
`deactivate`, `suspend`, `schedule-deletion`, `members remove`) asks first
(`hyperdjango.cliflags.confirm_destructive`): `--yes` answers for a script,
and with no terminal and no `--yes` it is refused (exit 2) rather than
skipped. The `purge-*` verbs act by default; `--dry-run` counts and changes
nothing.

Every listing is bounded. `--limit` (default 100, at most 1,000) sets the page
size and `--cursor` continues from the `next_cursor` a page printed (the
text output names the next page's whole command; a `--json` listing is
`{"results": [...], "next_cursor": ...}`, and a script continues until
`next_cursor` is null). The cursor is the keyset cursor the HTTP listings
hand out: opaque, signed, and bound to the listing and the organization it
was minted for. Counts are counted by PostgreSQL: `list` and `show` cost the
same number of statements for an organization of three members and one of
any size, and `invites list`, `keys list` and `audit` read one keyset page
in SQL.

`--json` goes after the verb (`hyper orgs list --json`), as on every `hyper`
command, and only a verb that answers in JSON takes it. A `--json` read
prints what the HTTP route answers for the same read, through
the same serializer, so a script written against one reads the other: `invites
list` is `GET /orgs/{slug}/invites`'s `InviteListSerializer`, `keys list` is
`GET /orgs/{slug}/keys`'s `APIKeyListSerializer` (the creator as
`created_by_user_id`, null for an organization's own key; `expires_at` null
for never), `audit` is `GET /orgs/{slug}/audit`'s `AuditPageSerializer`
(`created_at`, and the service history in `lifecycle` on the first page), and
`show` is the roster page `GET /orgs/{slug}/members` answers
(`OrgOperatorDetailSerializer`: `org_id`, `results`, `next_cursor`, plus
`organization` and `members_total`). An organization row (`list`, and `show`'s
`organization`) is `OrgOperatorSerializer`: `GET /orgs/{slug}`'s fields, the
service `state`, `active_members`, and `subscription` — the holding period as
`PUT /orgs/{slug}/plan` answers it (`plan`, `state`, `seats`, `valid_from`,
`valid_until`), null when none holds. Absent is null, never `""`; people are
named by id, as on the wire — the text table names them by username.
`scripts/test_orgs_cli_json_is_the_http_json.py` holds every read verb's keys to
its route's.

`--actor` is required for every subcommand that changes something: it names the
user the change is authorized against AND recorded against, so a command-line
mutation is as attributable as one made through the admin. A site superuser, or
an owner of the organization — except that `set-plan --seats`, and `set-plan`
onto a plan that is not `self_serve`, are operator writes: the actor needs
`subscription.admin`, which a superuser holds and no organization role does.
`invites list` reads and changes nothing, but
still takes one: the service authorizes a listing against a member who may
issue invitations, because seeing who has been invited is exactly as privileged
as inviting them.

`--app` imports an application module before running, and two subcommands need
what it brings. The plan registry a deployment declares becomes the set of names
`set-plan` accepts; without one, `set-plan` refuses rather than guessing. And
the `keys` verbs read the concrete API-key model out of what that application
installed (`installed_service(app).api_key_model`), because only the application
knows which table its keys live in; without `--app` naming one that installed
organizations with an `api_key_model=`, they refuse and say so.

`keys list` reads and takes an `--actor` for the same reason `invites list`
does: the service authorizes it against a member who may view the organization.
It never prints a secret or a stored hash — the raw key existed once, in the
response that minted it. `keys revoke` goes through `OrgService.revoke_api_key`,
the same authority `DELETE /orgs/{slug}/keys/{id}` uses, so the key's cached
verification is dropped at COMMIT rather than one cache lifetime later, the row
is deactivated rather than deleted, and the revocation is audited and announced.

`transfer` is `OrgService.transfer_ownership`: the new owner is granted the role
before anyone loses it and `owner_user_id` follows, audited against the actor.
Run by an owner it hands the role away; run by a superuser — repairing an
organization nobody owns, or one whose column names the wrong user — it grants
the role and moves the column without taking the role from anyone, and prints
who holds it afterwards. `members remove|suspend|unsuspend` are the service's
own methods, so the last-owner refusal and the seat check on unsuspending apply.
`subscription-state` is `OrgService.set_subscription_state` (`--until` an instant
with its UTC offset — a naive time is refused rather than guessed at — or
`open`); `start-trial` and `cancel-subscription` are the service's own verbs.

The two `purge-*` verbs count by default and change nothing. `purge-invites`
counts invitations that ran out unaccepted and ones withdrawn more than
`--older-than-days` ago, with a sample; it deletes nothing, and `--apply` is
refused by name, because the service has no method that removes an invitation
and a row deleted around it erases the trail withdrawal exists to keep.
`purge-keys` counts keys past their expiry that still say active (the verifier
already refuses them; every listing still counts them) and, with `--apply` and
an `--actor`, revokes up to `--limit` of them per run through
`OrgService.revoke_api_key` — one audit row and one cache drop each.

`--database` overrides `DATABASE_URL`.

---

## Testing

Build a fresh application per test: installation is per process, and
`uninstall_organizations` exists for the cases where one process needs several.
The suite scripts are the templates worth copying:

| Suite                                                                 | Shows                                                                                                         |
| --------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `scripts/test_orgs_install.py`                                        | Installing onto an application, the enforced order, the startup effects and the zero-cost claim               |
| `scripts/test_orgs_service.py`                                        | Driving `OrgService` against a real database, with signals and atomicity                                      |
| `scripts/test_orgs_session.py`                                        | What login materializes, and what switching rebuilds                                                          |
| `scripts/test_orgs_resolver.py`, `scripts/test_orgs_resolver_fuzz.py` | The resolution matrix, and that no claim ever resolves to a non-member organization                           |
| `scripts/test_orgs_guard.py`                                          | Every caller shape against every requirement                                                                  |
| `scripts/test_orgs_guarded_e2e.py`                                    | The same decisions over real HTTP, on both dispatch paths                                                     |
| `scripts/test_orgs_doctor.py`                                         | Each `hyper doctor --category orgs` verdict, against a deployment broken one way at a time                    |
| `scripts/test_orgs_readiness.py`                                      | The readiness component, and that it flips when the schema does                                               |
| `scripts/test_orgs_cli.py`                                            | `hyper orgs`, driven as a subprocess and read back from the rows                                              |
| `scripts/test_orgs_operator_surface.py`                               | Bounded statement counts, each doctor defect fired and cleared by its CLI fix, and every write verb's audit row |
| `scripts/orgs_cli_fixture_app.py`                                     | The smallest application `--app` can name: a plan registry, a key model, and one `install_organizations` call |

Run one with `uv run hyper-test orgs_install`.

---

## See also

- [Multi-tenancy](tenancy.md) — the isolation primitive organizations sit on
- [RBAC and permissions](auth-guide.md#roles-scoped-to-a-tenant) — how per-organization roles are stored and checked
- [Sessions](sessions.md) — what login materializes
- [HyperGuard](guard.md) — the requirement model `Require.org_*` extends
- [Usage metering](metering.md#organizations) — accounts, rollup and hierarchical quotas
- [Rate limiting](ratelimit.md#organization-plan-tiers) — plan-driven tiers
- [Signed API keys](signing.md#organization-owned-keys) — the key model behind `OrgAPIKeyAuth`
