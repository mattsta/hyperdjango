# Multi-Tenant SaaS

Project management SaaS where the organization _is_ the tenant. Membership,
per-organization roles, plans and seats, organization-owned API keys and the
tenant resolver all come from `hyperdjango.orgs`; the service adds projects,
tasks, comments, an audit trail and per-organization statistics.

## Quick Start

```bash
uv run hyper service run multi_tenant     # setup + seed + serve on the registry port
export BASE=http://127.0.0.1:<port>         # the URL it printed

# Log in. The organization is not chosen here: the session materializes every
# membership the account holds, with the roles it carries in each.
curl -c jar -H "Content-Type: application/json" \
     -d '{"username": "acme_admin", "password": "..."}' \
     $BASE/auth/login
curl -b jar $BASE/api/me

# Requests act in the session's organization...
curl -b jar $BASE/api/projects/

# ...or in another of the caller's own memberships, named by header.
curl -b jar -H "X-Org-ID: globex" $BASE/api/projects/
```

## Features

- `install_organizations()` wires the whole organizational layer in one call:
  API-key middleware, the membership-verified tenant resolver, metering, the
  login-time session enricher, the `Require.org_*` requirements, the
  organization tables and roles, the `/api/orgs/` routes and the admin views
- Projects, tasks, comments and audit entries are `TenantMixin` models, scoped
  to the organization automatically and matching nothing without one
- Per-organization RBAC roles — owner, admin, member, billing — so one account
  can be an owner in one organization and read-only in another
- Plans (free / pro / enterprise) with seats enforced on every membership write
  and a metered request limit projected onto the organization's meter account
- Organization-owned API keys (`OrgAPIKeyMixin`), scoped to their organization
  and revoked with the member who minted them
- Both product shapes from one codebase: one organization per account, or many
  with switching
- Cross-organization operator routes that opt out of scoping explicitly,
  `@guard(Require.superuser())`
- Accounts are platform users (`hyper_users`) and the account endpoints are
  the platform's `mount_account_routes`: login with the shared lockout and the
  security log, logout, and a password change that proves the current password
  and ends the account's other sessions. No open registration: accounts are
  provisioned by each organization's administrators
- A comment's author and an audit entry's actor are foreign keys to the
  platform account (`author_id`, `user_id` → `hyper_users`, `SET NULL` so the
  discussion and the trail outlive a removed account), never a stored
  username: who may edit or delete a comment is decided by the account id, and
  the name each response shows is read through `join_related`, so a renamed
  account shows its current name and a reused name owns nothing
- Request bodies declared by type (validation models as handler parameters):
  validated before the handler runs, documented in OpenAPI, refused with the
  unified 400
- API-key signing keys derived from the deployment's secrets
  (`API_KEY_SECRETS`, else `SECRET_KEY`) by `api_key_signing_keys`, and the
  meter engine installed with `set_meter_engine`
- OpenAPI docs at `/docs`, admin panel at `/admin/`

## The two membership modes

`MULTI_TENANT_MEMBERSHIP_MODE` selects the shape (see `config.py`):

| Mode               | Meaning                                                                                                                                 |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------------- |
| `single` (default) | An account belongs to exactly one organization. A second membership is refused by `OrgService`.                                         |
| `multi`            | An account belongs to several, claims one per request with `X-Org-ID`, and switches its active one with `POST /api/orgs/{slug}/switch`. |

```bash
MULTI_TENANT_MEMBERSHIP_MODE=multi uv run hyper setup \
    --app services.multi_tenant.app:app --drop \
    --seed services.multi_tenant.seed:run
MULTI_TENANT_MEMBERSHIP_MODE=multi uv run hyper run \
    --app services.multi_tenant.app:app --port "$PORT"  # the registry's port
```

Under `multi` the seed adds `roamer`, an admin in Acme and a plain member in
Globex — the same account seeing different rows, roles and permissions in each.

## Security model

The organization is a property of the caller's verified membership, never of
the request.

- A request resolves to an organization only through the session's materialized
  membership set or an organization API key. There is no path from a header to
  a tenant that membership did not already authorize.
- An `X-Org-ID` naming an organization the caller does not belong to is refused
  with 403 — never downgraded to the caller's own organization.
- An unauthenticated caller resolves no organization, so `Require.org_member()`
  denies it and every tenant-scoped query would match nothing regardless.
- An organization API key scopes the request to its own organization and to the
  roles its creator holds there. A forged key is rejected by the HMAC pre-check
  with no query at all; a revoked one, and one whose organization is suspended,
  are rejected too.
- Cross-organization reads live in the operator routes, which require a
  superuser session and opt out of scoping with an explicit `.unscoped()`.
- Suspending an organization (`POST /api/operator/organizations/{id}/suspend`)
  removes it from every session built afterwards and refuses its API keys.
  Sessions issued before the suspension keep their materialized membership
  until they expire — `SessionAuth` does not re-check the auth epoch — so
  suspension takes effect on the next login rather than on the next request.

`scripts/test_e2e_multi_tenant.py` covers each of these, under both membership
modes.

## API Endpoints

Product routes. An organization comes from the session, or from an `X-Org-ID`
header naming one of the caller's own memberships:

```
POST   /auth/login                     Log in; materializes memberships
POST   /auth/logout                    Drop the session
POST   /auth/password                  Change own password
GET    /api/me                         The session's memberships and roles
GET    /api/projects/                  List projects
POST   /api/projects/                  Create a project (owner/admin/member)
GET    /api/projects/{id}              Project detail with task count
GET    /api/tasks/                     List tasks (filter by project/state)
POST   /api/tasks/                     Create a task (owner/admin/member)
PATCH  /api/tasks/{id}                 Update a task (owner/admin/member)
GET    /api/tasks/{id}/comments/       List a task's comments
POST   /api/tasks/{id}/comments/       Comment on a task
PATCH  /api/comments/{id}              Edit own comment (author by account id, or org admin)
DELETE /api/comments/{id}              Delete own comment (author by account id, or org admin)
GET    /api/stats                      Usage, plan and seats
GET    /api/audit-log                  Audit trail (owner/admin)
```

Organization routes come from the framework and are mounted under `/api`:

```
GET    /api/orgs/                      My organizations
GET    /api/orgs/{slug}                Organization detail
POST   /api/orgs/{slug}/switch         Switch the active organization
GET    /api/orgs/{slug}/members        Members and their roles
POST   /api/orgs/{slug}/members        Add a member (membership.add)
DELETE /api/orgs/{slug}/members/{id}   Remove a member (membership.remove)
PATCH  /api/orgs/{slug}/members/{id}/roles
POST   /api/orgs/{slug}/invites        Invite by email
GET    /api/orgs/{slug}/keys           Organization API keys
POST   /api/orgs/{slug}/keys           Mint one (shown once)
GET    /api/orgs/{slug}/usage          Metered usage
GET    /api/orgs/{slug}/plan           Plan and entitlements
```

Operator routes (superuser session, cross-organization, explicitly unscoped):

```
GET    /api/operator/organizations
GET    /api/operator/stats
POST   /api/operator/organizations/{id}/suspend
POST   /api/operator/organizations/{id}/unsuspend
GET    /api/operator/isolation-demo
```

## HyperAdmin Panel

At `/admin/`. The service registers Project, Task, Comment and the activity trail; the
installer registers Organization, Membership, SubscriptionPeriod, the invites and the
API-key model, together with the organization switcher.

## Project Structure

```
multi_tenant/
    app.py          Models, plans, guard chains, product and operator routes
    config.py       SiteConfig: branding, membership mode (secrets are settings)
    seed.py         Organizations, members and roles through OrgService
    templates/      (reserved for future HTML views)
```
