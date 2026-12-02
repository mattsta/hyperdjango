# OrgSaaS — organizational users, in two product shapes

A deployable workspace product: projects, tasks and comments owned by
organizations, with members, per-organization roles, invitations,
organization-owned API keys, plans with seats and entitlements, usage that rolls
up from the member to the organization, and a plan-driven rate tier.

It is the canonical consumer of [`hyperdjango.orgs`](../../docs/organizations.md).
All of the above is the framework's; what this service adds is a domain
(`models.py`), some pages, and one configuration value.

## The one flag

`ORG_SAAS_MEMBERSHIP` picks the product. `app.py` turns it into an `OrgPolicy`
in `build_policy()` and hands that to `install_organizations` — nothing else in
the service branches on it.

|                          | `multi` (default)                                         | `single`                                                                 |
| ------------------------ | --------------------------------------------------------- | ------------------------------------------------------------------------ |
| Signup                   | open                                                      | open, but you belong to nothing until invited                            |
| Creating an organization | anyone                                                    | staff, or `organization.create`                                          |
| Memberships per user     | many                                                      | exactly one                                                              |
| Personal organization    | yes, one per account                                      | no                                                                       |
| Switching                | yes — session switch or the `x-org-id` header             | no; a selection header is refused                                        |
| No organization          | served unscoped — every account has a personal one anyway | denied ahead of every route (`require_org`), except the onboarding paths |
| Shaped like              | GitHub                                                    | an invitation-only B2B SaaS                                              |

### Onboarding the first user (`single`)

Under `require_org` an account that belongs to nothing is refused everywhere —
which would include the route that gives it an organization. The policy names
the exceptions in `exempt_paths`: `/onboarding` and `/logout` here, plus
`/api/orgs/` and `/api/invites/` which `install_organizations` adds for the
routes it mounts. An exempt path grants no organization; it only declines to
deny, so an unscoped query still returns nothing.

So the walk in is: log in — signing in with no organization lands on
`/onboarding` rather than the dashboard — read what to do, `POST
/api/invites/accept` with the token, log in again (accepting bumps the auth
epoch, which invalidates the session that predates the membership), and from
then on every request is scoped to the organization.

## Run it

```bash
# The GitHub-shaped product
uv run hyper service run org_saas                     # prints its URL: $BASE below

# The organization-first product
ORG_SAAS_MEMBERSHIP=single uv run hyper service run org_saas
```

`hyper service run` sets the database up, seeds it and serves. The manual
equivalent:

```bash
uv run hyper setup --app services.org_saas.app:app --drop \
    --seed services.org_saas.seed:run
uv run hyper run --app services.org_saas.app:app --port "$PORT"  # the registry's: `uv run hyper service info org_saas`
```

Set `ORG_SAAS_MEMBERSHIP` for **both** commands: the seed builds a tenancy the
shape can express, and the server enforces the shape.

Seed accounts — passwords come from `HYPER_SEED_PASSWORD` or are generated and
printed to the startup log (see [Bundled Services](../../docs/services.md#seed-credentials--dynamic-by-default)):

| User    | In `multi`                                               | In `single`          |
| ------- | -------------------------------------------------------- | -------------------- |
| `ada`   | owner of Acme, plus a personal organization              | owner of Acme        |
| `grace` | `admin` in Acme, `member` in Globex, plus a personal one | `admin` in Acme only |
| `linus` | owner of Globex, plus a personal one                     | owner of Globex      |

Acme is seeded on the `team` plan, Globex on `free`.

## The tour

Log in as `ada` at `$BASE/login`, then:

1. **Dashboard** (`/`) — the active organization's projects, and under `multi`
   the organization switcher. Nothing on the page filters by organization: the
   request is already scoped to one.
2. **Members** (`/members`) — who is in this organization, the roles they hold
   _here_, and the seat count the plan allows.
3. **Plan** (`/plan`) — the plans and what each grants. Upgrade with
   `PUT /api/orgs/acme/plan` `{"plan": "team"}`.
4. **Usage** (`/usage`) — every request is metered against the caller's member
   account, whose parent is the organization's, so the total is one query over
   the subtree and the table below it is the same total per member.
5. **API keys** (`/keys`) — mint one with
   `POST /api/orgs/acme/keys` `{"name": "ci", "scopes": "*"}` and call the API
   with `Authorization: Bearer <key>`. The key acts inside its own organization
   and cannot be moved out of it by any header.
6. **Admin** (`/admin/`) — organizations, memberships, invites, subscriptions
   and keys, with the organization switcher.
7. **OpenAPI** (`/docs`).

Things worth trying because they are refused:

```bash
# Claim an organization you do not belong to — 403, never a quiet fallback
curl -H "x-org-id: globex" -b cookies $BASE/api/projects

# Delete a project as a plain member — 403, the admin role gates it
curl -X DELETE -b cookies $BASE/api/projects/1

# Use a feature the plan does not include — 403 until the plan changes
curl -b cookies $BASE/api/support

# Add a member past the plan's seats — 409
curl -X POST -b cookies -d '{"user_id": 4}' \
     $BASE/api/orgs/globex/members
```

## API

The organization API (`/api/orgs/...`, `/api/invites/accept`) is the framework's
mounted router — see [Organizations → Routes](../../docs/organizations.md#routes).
This service adds:

| Route                                                          | Guard                                         | Does                                            |
| -------------------------------------------------------------- | --------------------------------------------- | ----------------------------------------------- |
| `POST /api/auth/signup`, `/api/auth/login`, `/api/auth/logout` | —                                             | accounts and sessions                           |
| `GET /api/me`                                                  | authenticated or keyed                        | who you are, where you act, and under what plan |
| `GET,POST /api/projects`                                       | `org_member`                                  | list and create, inside the plan's project cap  |
| `DELETE /api/projects/{id}`                                    | `org_role("admin")`                           | delete                                          |
| `GET,POST /api/projects/{id}/tasks`                            | `org_member`                                  | tasks                                           |
| `POST /api/tasks/{id}/state`                                   | `org_member`                                  | move a task along                               |
| `GET,POST /api/tasks/{id}/comments`                            | `org_member`                                  | comments                                        |
| `GET /api/support`                                             | `org_member` + `priority_support` entitlement | the plan-gated feature                          |
| `GET /api/usage`                                               | `org_member`                                  | the organization total and the per-member split |

Pages: `/`, `/members`, `/usage`, `/plan`, `/keys`, `/login`, `/register`.

## Configuration

All values are `ORG_SAAS_*` environment variables or `site.toml` keys — copy
`site.toml.example`. Framework settings (`HYPER_DATABASE_URL`,
`HYPER_SESSION_SECRET`, `HYPER_ADMIN_SECRET`, `HYPER_CSRF_SECRET`) resolve
through the settings system as usual. The organization API keys are signed
with keys derived from `HYPER_SECRET_KEY` (or `HYPER_API_KEY_SECRETS`, newest
first, to rotate); a production process with neither refuses to start.

| Variable                                                         | Default                  | Meaning                                                                 |
| ---------------------------------------------------------------- | ------------------------ | ----------------------------------------------------------------------- |
| `ORG_SAAS_MEMBERSHIP`                                            | `multi`                  | the product shape                                                       |
| `ORG_SAAS_NAME`, `ORG_SAAS_TAGLINE`, `ORG_SAAS_THEME_PRIMARY`, … | see `config.py`          | white-label branding                                                    |
| `ORG_SAAS_RATE_LIMIT_WINDOW_SECONDS`                                     | `60`                     | the tiered limiter's window, in seconds                                 |
| `ORG_SAAS_RATE_LIMIT_FREE` / `_TEAM` / `_BUSINESS`               | `600` / `6000` / `60000` | requests per window per plan tier                                       |

## Plans

Declared in `app.py`; a subscription period only names one.

| Plan             | Seats     | Entitlements                                   | Projects  | Rate tier  |
| ---------------- | --------- | ---------------------------------------------- | --------- | ---------- |
| `free` (default) | 2         | `api_keys`                                     | 3         | `free`     |
| `team`           | 5         | `api_keys`, `priority_support`                 | 50        | `team`     |
| `business`       | unlimited | `api_keys`, `priority_support`, `audit_export` | unlimited | `business` |

## Tests

```bash
uv run hyper-test e2e_org_saas
```

Drives the whole tour on the native server once per shape, then re-drives the
`multi` decisions in-process through `TestClient` and asserts both dispatch
paths answered the same.
