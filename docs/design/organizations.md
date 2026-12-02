# Organizations: The Membership Authority

Design notes behind `hyperdjango.orgs` — what the layer is, which decisions it
rests on, and what it costs. The user guide is [Organizations](../organizations.md);
this file is the reasoning underneath it.

The layer answers one question — _does this caller belong to this
organization, and as what_ — and every other subsystem consumes the answer
instead of re-deriving it. Tenancy isolates rows by tenant, RBAC decides what a
user may do, metering counts what they used, rate limiting shapes how fast.
Before this layer each of those had a hook where membership should have been
and the documentation told the application to fill it in; every service that
needed organizations built its own membership table and its own "does this
caller belong here" check, and no two agreed.

## One authority per concern

The layer's shape is this table. Each row is a decision a later edit could
quietly undo, so most of them are pinned by a gate rather than by convention
(`tests/test_no_org_authority_drift.py`).

| Concern                               | The one authority                                                                                           | Pinned by                                                               |
| ------------------------------------- | ----------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------- |
| Does this user belong here            | `Membership` — one table, `ACTIVE`/`SUSPENDED` (an invitation is an `OrgInvite`)                                                    | —                                                                       |
| What may they do here                 | RBAC: `UserGroup` rows scoped by `tenant_id`, never a role column on `Membership`                           | `test_role_tree_walk_defined_once`                                      |
| Which organization is this request in | `make_org_resolver(policy)`, run by `TenantMiddleware`                                                      | —                                                                       |
| Who writes membership                 | `OrgService`: one transaction per method, signals after commit                                              | —                                                                       |
| What account does usage land on       | `org_account` / `member_account` / `user_account` in `hyperdjango.metering`, and `resolve_account(request)` | `test_account_ids_built_once`                                           |
| What a plan costs                     | nothing here — `hyperdjango.pricing` rates metering reports                                                 | `test_orgs_package_carries_no_price`, `test_orgs_never_imports_pricing` |

The role decision is the load-bearing one. Roles live in RBAC because a user
must be able to be an admin in one organization and a viewer in another, and
because a role column on the membership row would make this package a second,
weaker permission authority that only it could read. The cost is that a role
change is an RBAC write as well as a membership write, which is why every
mutation goes through `OrgService`: the row, the grant, the meter account, the
session invalidation and the signal are one transaction and one place.

## Invariants

Several of these are enforced by the database rather than by the code that
writes it, which is the difference between an invariant and a habit.

- **One default membership per user.** A partial unique index on `(user_id)
WHERE is_default` makes "a user has exactly one active organization" true in
  the schema. It is declared in `Meta.indexes` on the model, so `hyper setup`
  creates it like every other index.
- **One live key name per owner per organization.** Two partial unique indexes,
  because SQL's `NULL != NULL` would exempt organization-owned keys (which have
  no creator) from a plain `unique_together`. Both are restricted to
  `is_active`, so a revoked key keeps its row for audit without reserving its
  name forever.
- **An organization always has an owner.** Removing the last one, or
  transferring ownership away from it, is refused.
- **`MembershipMode.SINGLE` means one.** Enforced at the write, not at read
  time: a second active membership is refused, so resolution can short-circuit
  on the only membership there is.
- **Resolution fails closed.** A claim naming an organization the caller does
  not belong to raises `TenantResolutionError` → 403, never a quiet downgrade
  to the caller's own organization. No path serves a request unscoped because
  resolution went wrong.
- **A REJECT cap denies.** `install_organizations` refuses at startup to wire a
  plan registry whose `Enforcement.REJECT` limits would not be enforced.
  Projecting the quota row and then not reading it is the worst of both — the
  cap is visible, the usage is exact, every request is served — and the bill is
  the first symptom.

## Seams into core

An application that never calls `install_organizations` creates no table,
registers no middleware and pays nothing. That is a structural claim, so it is
pinned too: core may name `hyperdjango.orgs` at exactly three touch points —
`conf.py` for the settings, `request.py` for the typed `api_principal` field,
and `metering.py` for the account scheme its resolver serves
(`test_core_names_orgs_only_at_touch_points`).

Everything else attaches the other way round, through seams core already had:

| Core seam                                   | What organizations put there                                                         |
| ------------------------------------------- | ------------------------------------------------------------------------------------ |
| login session enrichment                    | memberships, active organization, per-organization roles and permissions             |
| the `Require` registry                      | `org_member`, `org_role`, `org_permission`                                           |
| `TenantMiddleware(resolve_tenant=)`         | the membership-verified resolver                                                     |
| `MeteringMiddleware(account_resolver=)`     | `resolve_account`                                                                    |
| `TieredRateLimitMiddleware(tier_resolver=)` | `make_plan_tier_resolver(registry)` — wired by the application, not by the installer |
| `HyperAdmin`                                | `register_org_admin`, plus the organization switcher                                 |

The session seam is where the cost model comes from. Membership is materialized
**once, at login**, so the request path scans a short list instead of reading
the database; changing the active organization is a session rebuild rather than
an in-place mutation, so roles and permissions can never disagree with the
organization they were computed under.

## What it costs

Measured on one machine (Apple M3, Python 3.14t free-threading, release build),
on the layer's benchmark and the probes that produced these numbers.

| Shape                           | Cost                                                                                                  |
| ------------------------------- | ----------------------------------------------------------------------------------------------------- |
| Not installed                   | zero: no table, no middleware, no per-request work                                                    |
| Installed, no meter engine      | 0 database statements per request, ≈1 µs of Python; −2.2% at wire speed, inside the run-to-run spread |
| Installed with a meter engine   | −37.6% throughput (≈35,900 rps on the probe), rising monotonically to 64 concurrent connections       |
| Resolver + `Require.org_member` | 1.05 µs at one membership, 1.17 µs at fifty                                                           |
| API-key request, warm cache     | 0 statements, ≈8.5 µs of signature pre-check                                                          |
| Forged key                      | 0 statements, 251 ns — refused before any query                                                       |
| Login                           | 7 → 12 statements, 615 → 1,115 µs, once per session                                                   |

The metering line is the one worth understanding. Recording usage inline put a
three-statement write transaction on every request, and every request from one
account contended for the same aggregate row, so throughput peaked at four
concurrent connections and _fell_ from there — a per-account ceiling no
hardware moves. Usage is now buffered and the aggregate deltas coalesced by a
background flusher: N requests cost one multi-row event insert and one upsert
carrying the summed delta. The event log stays exact; a quota reads the buffer
as well as the written rows, so a cap cannot be overshot inside a flush
interval; and backpressure at the cap is a synchronous flush, never a drop,
because usage is billable.

Two per-process caches bound what the request path can grow. The subscription
snapshot has a 30-second TTL — the worst-case delay before a plan change made
in one process is seen by another — and is capped at 25,000 organizations. The
verified-key snapshot has `ORG_API_KEY_CACHE_TTL_SECONDS` (default 5 s) and is capped
at 4,096 entries, so a caller presenting thousands of distinct keys cannot grow
the map. Both evict recency-aware, so the keys traffic actually uses survive a
flood of cold ones.

## Decisions the implementation reversed

- **A personal organization under `MembershipMode.SINGLE` is refused, not
  auto-created.** The design recommended auto-creating one named after the
  user, so an organization-first product with open signup would still have
  exactly one organization per user. The policy raises instead: a personal
  organization is by definition an additional membership, which `SINGLE`
  forbids. The onboarding problem that recommendation was solving — a fresh
  user belongs to nothing, and `require_org` denies every route — is answered
  by `exempt_paths`, which declines to deny on the routes that hand out a
  membership and grants nothing else.
- **The default account resolver is public.** It was sketched as a private
  `_default_account_id(request)` inside the package. It ships as
  `resolve_account(request)` in `hyperdjango.metering`, re-exported from
  `hyperdjango.orgs`, so an organization-aware application and a plain one
  resolve an account through the same function.
- **Role templates are seeded by their own call.** `ensure_org_tables` creates
  the tables and their indexes; `ensure_org_roles` seeds the four global role
  templates and the permissions they carry. The installer calls both at
  startup, and a seed or a migration that wants roles without starting a server
  calls the second directly.
- **Non-metered limits are checked by a function, not by the service.**
  `check_limit(org_id, feature, current, registry, db=None)` in
  `hyperdjango.orgs.plans` takes the current value from the caller, because the
  layer does not know how to count the application's projects.

## Known limits

- **Organizations are flat.** There is no tree of organizations: structure
  inside one is teams (a team-level membership reusing the membership table
  with a `team_id`), and a parent/child hierarchy would first need an answer to
  what a parent's owner may do in a child. The unread `parent_id` column that
  advertised one was dropped.
- **Permissions are materialized for the active organization only**, so a
  permission check against a per-request organization claim denies unless the
  caller is a superuser — switch into the organization to get them. Fail-closed
  and deliberate: the alternative is a database read per request.
- **An API key carries scopes, not RBAC grants**, so `Require.org_permission`
  passes a key only on the `"*"` scope.
- **No payment provider.** A subscription is a ledger of `SubscriptionPeriod`
  rows with signals. What
  a seat or an overage _costs_ is `hyperdjango.pricing`, and the dependency
  runs pricing → metering, never organizations → pricing.
- **Cross-organization sharing is an application concern.** The tenancy
  primitive isolates rows by one organization; spanning them is `.unscoped()`
  on the application's own models.
