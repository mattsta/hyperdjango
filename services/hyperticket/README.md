# HyperTicket

A multi-organization SaaS helpdesk, and the platform's largest demonstration of
the organizational layer. An organization is the tenant, its people are members
with per-organization roles, its plan is declared in code, its usage is metered,
and its machine callers present organization-owned API keys — none of which this
service implements. What is here is a ticketing product: tickets, SLA,
workflows, teams, a customer portal and a realtime feed.

## Architecture

The shape of the service is "the framework owns identity and organizations; the
service owns the helpdesk".

**What the framework owns.** One call wires it:

```python
orgs = install_organizations(
    app,
    policy=POLICY,
    plans=PLANS,
    api_key_model=OrgAPIKey,  # hyperdjango.orgs.keys — the platform key model
    meter_engine=_engine,
    admin=admin,
    routes_prefix="/api",
)
```

- `hyperdjango.orgs.Organization` is the tenant root. Every one of the service's
  28 `TenantMixin` models scopes to an organization id, unchanged.
- `Membership` is the single answer to "who belongs here". Agents and portal
  customers are both members; a role name is the only difference between them.
- The tenant resolver verifies every organization claim against the membership
  set materialized into the session at sign-in, so a request can only ever be
  scoped to an organization the caller actually belongs to — with no database
  read on the request path.
- `Require.org_role(...)` evaluates roles for THIS organization, which is what
  lets one account be a plain agent at one helpdesk and a team lead at another.
- `OrgAPIKeyAuth` verifies a presented key on every request and turns it into
  the request's principal; a removed member's keys go with their membership.
- `MeterEngine` counts usage against the organization's account, and a plan's
  metered caps are projected onto it as quotas.

**What the service owns.**

- `models/` — tickets, comments, SLA, workflow, teams, tags, and the per-
  organization configuration rows (`OrgSettings`, `TenantTheme`) and
  `MemberProfile`, the helpdesk's own view of a member (display name, avatar,
  routing ceiling, portal verification). Organization API keys are the
  platform's `OrgAPIKey` (`hyper_org_api_keys`), minted and revoked through
  `orgs.create_api_key` / `orgs.revoke_api_key`.
- `members.py` — the one place a request's session and organization become a
  `Member`: who the caller is, what they may do, what the helpdesk shows for
  them. Both portals and every roster read go through it.
- `plans.py` — the plans and their prices. Caps are
  `hyperdjango.orgs.Plan`/`Limit`; each plan's monthly price is a
  `hyperdjango.accrual` instrument (`PLAN_PRICES`) and overages are
  `hyperdjango.pricing` `Decimal` amounts on a rate card. There is no cents
  column anywhere: a per-ticket overage of a third of a cent is a real price,
  and an integer-minor-units column cannot hold one.
- `billing.py` — the subscription bill, through the platform's recurring
  close: a plan change re-bills its month as it commits (the old plan credited
  for the days it no longer holds, the new one billed for the rest, each
  exactly), and a daily sweep posts each organization's new month, re-closes
  the previous one for its first three days, and fails the scheduled task
  (`PlanBillingFailed`) naming every organization it could not bill. Each close
  reads the organization's periods itself under the organization's billing
  lock, so the sweep and a plan change's close never bill from a stale read.
- `metering.py`, `middleware.py` — the meters the product records against, and
  the two places a helpdesk can outgrow its plan.

### Roles

Seniority is granted, not inferred. A member hired as an admin is granted
`admin`, `team_lead` and `agent` inside the organization, so every check is one
set lookup against the session and the roster, the template and the route can
never disagree about what somebody is. A portal customer holds `customer` and
nothing else.

| helpdesk role   | organization roles granted    |
| --------------- | ----------------------------- |
| admin           | `admin`, `team_lead`, `agent` |
| team lead       | `team_lead`, `agent`          |
| agent           | `agent`                       |
| portal customer | `customer`                    |

### Plan caps, and where each is enforced

| feature                  | enforced by                                                                                                                                                                                                                                                |
| ------------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| agent seats              | `Plan.seats` with `seat_roles` (the agent role), by the organizations write authority on every join, re-role and reactivation                                                                                                                              |
| `tickets_per_month`      | a metering quota on `tickets/tickets_created`                                                                                                                                                                                                              |
| `storage_bytes`          | a metering quota on `storage/attachment_bytes`                                                                                                                                                                                                             |
| `api_requests_per_month` | a metering quota on `http_requests/requests`                                                                                                                                                                                                               |
| `ai_tokens_per_month`    | a metering quota on `ai/tokens`                                                                                                                                                                                                                            |
| `custom_fields_count`    | `check_limit` against the schema length                                                                                                                                                                                                                    |
| `audit_retention_days`   | `check_limit`, read per organization by the activity-log purge                                                                                                                                                                                             |
| `webhook_count`          | declared and published on the plan page. This service has no webhook feature yet, so nothing binds it; the plan says what a helpdesk would get, and the one call site to add when webhooks land is a `check_limit` at the point an endpoint is registered. |
| `sso_enabled`            | an entitlement, not a number                                                                                                                                                                                                                               |

A metered cap needs no month arithmetic anywhere in the service: `set_plan`
projects it as a monthly quota on the organization's meter account, and metering
counts the current bucket over the whole organization subtree — so a member's
ticket counts against the organization's allowance and last month's tickets do
not.

A seat here is an _agent_ seat, and a portal customer is also a member. Each
plan declares `seat_roles` (the agent role), so `Plan.seats` counts only the
members holding it — a helpdesk pays for the staff it employs, not for the
customers it serves — and the organizations layer holds every seat-taking write
to that count.

### Membership shape

`HYPERTICKET_MEMBERSHIP` decides how an account relates to the organizations it
works for. Nothing else in the service branches on it.

- `single` (default) — organization-first. An account belongs to exactly one
  organization, arrives by invitation, never switches. This is what a support
  desk is: the people who answer Acme's tickets work at Acme.
- `multi` — an account may staff several organizations: the contractor, or an
  outsourced support provider. The active organization is chosen at sign-in from
  the organization the login form names, and a request may select another
  membership through the organization header. Isolation is identical either way.

## Setup

```bash
uv run hyper setup --app services.hyperticket.app:app --drop \
    --seed services.hyperticket.seed:run
uv run hyper run --app services.hyperticket.app:app --port "$PORT"  # the registry's: `uv run hyper service info hyperticket`
```

Or with the shape flipped:

```bash
HYPERTICKET_MEMBERSHIP=multi uv run hyper service run hyperticket
```

## Credentials

Seed passwords are not hardcoded. They resolve from
`HYPER_SEED_PASSWORD_<LOCALPART>` / `HYPER_SEED_PASSWORD` (per-account falls back
to global) and `HYPER_ADMIN_PASSWORD` for the HyperAdmin panel user, or are
generated randomly and printed to the seed log if neither is set. An account's
username IS its email address, which is what both sign-in forms ask for.

**Acme Corp** (professional plan):

- `admin@acme.com` — admin (and the organization's owner)
- `alice@acme.com` — team lead
- `bob@acme.com`, `carol@acme.com` — agents
- Portal customers: `cust1@example.com`, `cust2@example.com`, `cust3@example.com`

**Globex Inc** (enterprise plan):

- `admin@globex.com` — admin and owner
- `grace@globex.com` — team lead
- `henry@globex.com` — agent
- Portal customers: `client1@partner.com`, `client2@partner.com`

Under `HYPERTICKET_MEMBERSHIP=multi` the seed also contracts `bob@acme.com` to
Globex as a team lead: one account, a different standing in each helpdesk.

## Key Routes

**Auth**

- `GET|POST /auth/agent/login` — staff sign-in (email + password + org_slug)
- `GET|POST /auth/customer/register` — portal registration
- `GET|POST /auth/customer/login` — portal sign-in

**Agent portal**

- `GET /tickets/` — ticket list (cursor-paginated, filterable)
- `GET /tickets/new` — create ticket form
- `GET /tickets/{id}` — ticket detail with comments, timeline, tags
- `POST /tickets/{id}/assign` — assign a member or a team
- `POST /tickets/{id}/close` — close (records a resolution against the meter)
- `POST /tickets/{id}/reopen` — reopen
- `POST /tickets/{id}/transition` — move to another state (`state_id`,
  `comment`), as the organization's state transitions allow; a transition
  marked `requires_approval` is refused and a pending approval of the move is
  requested instead (close, bulk and reopen alike)
- `POST /tickets/{id}/merge` — merge into another ticket (closes the source,
  through the same transition check)
- `POST /approvals/{id}/approve` — approve a requested move; the approver
  carries it out through the same transition check, the approval being the
  sign-off the transition asks for
- A workflow rule's `set_state` moves a ticket only along a transition that
  asks no comment or approval; any other is refused when the rule is saved and
  skipped (`rule_skipped` on the ticket's history) when it fires
- `POST /tickets/{id}/split` — split into a new ticket
- `POST /tickets/{id}/comments` — add a comment (public or internal)
- `GET /tickets/{id}/timeline` — activity timeline
- `GET /board/` — kanban board
- `GET /search/` — full-text search

**Customer portal**

- `GET /portal/tickets/` — the caller's own tickets, and no other customer's
- `GET /portal/tickets/new` — submit a ticket
- `POST /portal/tickets/{id}/comment` — add a comment
- `POST /portal/tickets/{id}/rate` — CSAT rating (1-5)

**JSON API**

- `POST /api/tickets {"title", "description", "external_ref", "external_url",
  "ticket_type"}` — another system opens a ticket about something of its own
  (HyperPager, for an incident). An agent's session or an organization key with
  `hyperticket.tickets.write`; the caller is the customer of record; the type
  defaults to `incident`, at its default priority. `external_ref` is the
  idempotency key: the same reference again answers the ticket already opened
  (200, `created: false`) instead of a second (201); `external_url` (http or
  https) is the back-link, at the end of the description. 429 past the plan's
  monthly allowance.
- `GET /api/tickets` — the organization's tickets. Reachable with a session or
  an organization API key: it demands the agent role, not a session.
- `GET /api/orgs/...`, `GET /api/invites/...` — the organizations layer's own
  routes (members, invitations, keys, usage), mounted by the installer.

**Management**

- `GET /agents/` — the organization's staff
- `POST /agents/new` — hire: an account, a membership, the roles for the level
- `GET /teams/`, `GET /tags/`
- `GET /dashboard/`, `GET /analytics/{agents,teams,volume}/`
- `GET /tickets/export/` — export (CSV/JSON)
- `GET /approvals/`, `GET /saved-views/`, `GET /templates/`,
  `GET /canned-responses/`
- `GET /plans/` — the current plan, every plan it could become, and what each
  costs, as exact decimal strings
- `GET /billing/` — this month's subscription bill (`subscription.view`: the owner
  and the `billing` role; reading the bill does not need the right to change the plan): the paid periods, every ledger line with its share of the month,
  and the total, as exact decimal strings

**Admin**

- `GET /admin/` — HyperAdmin, including the organization models
- `GET /manage/settings/` — organization settings and plan usage
- `GET /manage/api-keys/` — mint and revoke organization API keys
- `GET /manage/custom-fields/` — custom field schema (capped by the plan)

**Infrastructure**

- `GET /health`, `GET /ready`, `GET /metrics`

## Seed data

- 2 organizations created through `OrgService`, on the professional and
  enterprise plans
- Staff and portal customers as members with roles; no password column exists in
  this service
- Workflow configuration per organization: 7 states, 4 priorities, 5 ticket
  types, 15 transitions
- Teams, tags, skills, an SLA policy and an escalation rule
- Sample tickets with comments and tags (Acme 10, Globex 8)

## Notes for anyone extending this

- Revoke a key through `orgs.revoke_api_key(actor, org_id, key_id)`, never a
  bare queryset update: revocation has two halves, the row and the
  verification the key middleware has cached for it, and it is a write the
  organization authorizes and audits.

## Tests

```bash
uv run hyper-test hyperticket
```

Covers models and isolation, plans/quotas/pricing, SLA and workflow, adapters,
realtime, stress, the application e2e, the feature routes, and the full
lifecycle — the last of which also runs the whole suite again under
`HYPERTICKET_MEMBERSHIP=multi`.
