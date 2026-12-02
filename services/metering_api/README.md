# Metering API — a metered API billed to an organization

An LLM-style API whose subject, payer and quota are the **organization**. It is
the half of the organizations story that a single-tenant app cannot show: a
member's usage rolling up to the company that pays for it, and one allowance
binding every member of it.

```
org:{org_id}                     ← where the plan's quota hangs
  ├── user:{alice}:org:{org_id}  ← what Alice spent, inside this company
  └── user:{bob}:org:{org_id}    ← what Bob spent, inside this company
```

Alice and Bob record against their own accounts. The recursive rollup makes the
organization's total the sum of theirs, and `MeterEngine.check_quota` walks the
ancestors — so the 10,000 tokens the company bought are spent by whoever gets
there first, and the other is refused by a quota, not by a column.

## One concern, one authority

| Question                     | Answered by                                                                                |
| ---------------------------- | ------------------------------------------------------------------------------------------ |
| Who signs in                 | `hyperdjango.auth.user.User`                                                               |
| Who is billed                | `Organization` + `Membership`, from `install_organizations`                                |
| Who a machine caller is      | `APIKey(OrgAPIKeyMixin, …)` + `OrgAPIKeyAuth`                                              |
| What a subscription is worth | a code-declared `Plan` whose token allowance is a metered `Limit`, projected by `set_plan` |
| What was used                | `MeterEngine`, on the `llm_usage` meter                                                    |
| What it costs                | a `RateCard` of per-million `Decimal` prices, applied at read time                         |
| How fast a caller may go     | a flat per-minute limiter with IETF `RateLimit` headers                                    |

There is no `Account` table any more. What used to be one row playing three
parts — the person, the billing entity and the metering subject — is those
three authorities.

## Plans

| Plan             | Seats     | Tokens / month | Includes                                          |
| ---------------- | --------- | -------------- | ------------------------------------------------- |
| `free` (default) | 3         | 10,000         | `completions`                                     |
| `pro`            | 10        | 100,000        | `completions`, `usage_export`                     |
| `enterprise`     | unlimited | unlimited      | `completions`, `usage_export`, `priority_support` |

The allowance is metered, so it is shared by every member and enforced before a
request runs. The request-rate limit is flat (60/min) and deliberately not
plan-driven: a second plan-shaped limit would be a second authority saying what
a subscription is worth.

## Membership shape

`METERING_API_MEMBERSHIP` defaults to `single`, and here that is the product
rather than a default worth flipping: an account exists to act inside the one
organization that is billed for it, there is nothing to switch between, and a
member's spend can only ever land where it is paid for. `multi` is available for
a deployment that resells the same API to independent teams sharing one login.

## Setup

```bash
uv run hyper setup --app services.metering_api.app:app --drop \
    --seed services.metering_api.seed:run
uv run hyper run --app services.metering_api.app:app --port "$PORT"  # the registry's: `uv run hyper service info metering_api`
```

The seed creates three companies; passwords come from `seed_password()` (read
the log lines, or set `HYPER_SEED_PASSWORD`).

| Company   | Plan                 | Members                                                     |
| --------- | -------------------- | ----------------------------------------------------------- |
| `acme`    | free (10,000 tokens) | `free@example.com` (owner), `teammate@example.com` (member) |
| `bigcorp` | pro                  | `pro@example.com`                                           |
| `initech` | enterprise           | `enterprise@example.com`                                    |

`acme` is the interesting one: two members, one allowance.

## Endpoints

| Route                              | Purpose                                                          |
| ---------------------------------- | ---------------------------------------------------------------- |
| `POST /auth/login`                 | Sign in with email + password                                    |
| `POST /auth/logout`                | Drop the session                                                 |
| `GET /api/v1/me`                   | Who you are, your organization, your metering account, your plan |
| `POST /api/v1/completions`         | A simulated completion — metered, and refused at the allowance   |
| `GET /api/v1/usage`                | Usage and cost: the organization total and the member split      |
| `GET /api/v1/usage/quota`          | What is left, read from the same call that enforces it           |
| `GET /api/orgs/…`                  | Members, invitations, keys, plan (the framework's own routes)    |
| `GET /health`, `/docs/`, `/admin/` | Health, Swagger UI, admin panel                                  |

### A completion

`$BASE` is the URL `uv run hyper service run metering_api` prints.

```bash
curl -X POST "$BASE/api/v1/completions" \
  -H "Authorization: Bearer sk_org_YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Write a haiku about metering"}'
```

```json
{
  "text": "Simulated completion for: ...",
  "account_id": "user:3:org:1",
  "usage": {
    "tokens_in": 5,
    "tokens_out": 61,
    "total_tokens": 66,
    "duration_ms": 212
  },
  "cost": {
    "currency": "USD",
    "amount": "0.0000498",
    "display": "0.00",
    "lines": [
      {
        "dimension": "tokens_in",
        "quantity": "5",
        "unit_price": "2E-7",
        "amount": "0.000001"
      }
    ]
  }
}
```

Once the organization's allowance is spent every member gets **429** with the
limit named, until the plan is raised — one `PUT /api/orgs/{slug}/plan` lifts it
for everyone, with nothing changed per member.

### Usage

`GET /api/v1/usage` names the account ids, because they _are_ the rollup:

```json
{
  "org_id": 1, "account_id": "org:1", "plan": "free",
  "usage": {"requests": 4, "tokens_in": 1005, "tokens_out": 240,
            "tokens": 1245, "duration_ms": 233.5},
  "cost": {"currency": "USD", "amount": "0.000393", "display": "0.00"},
  "members": [
    {"user_id": 2, "username": "alice", "account_id": "user:2:org:1", "tokens": 1100, "cost": {...}},
    {"user_id": 3, "username": "bob",   "account_id": "user:3:org:1", "tokens": 145,  "cost": {...}}
  ]
}
```

`duration_ms` is a gauge and is averaged; everything else is summed. `amount` is
the exact unrounded `Decimal`; `display` is rounded once, for a screen.

### Prices

| Dimension    | Price              |
| ------------ | ------------------ |
| `tokens_in`  | 0.20 per 1M tokens |
| `tokens_out` | 0.80 per 1M tokens |

1,000 input tokens is exactly `0.0002` — no minor units, no float money, and no
stored amount anywhere in the service.

### Rate-limit headers

Every response carries them:

```
ratelimit-policy: "api-minute";q=60;w=60
ratelimit: "api-minute";r=58;t=42
x-ratelimit-limit: 60
```

A 429 from the limiter is RFC 9457 Problem Details; a 429 from the token
allowance is the service's own message naming the organization's limit.

## Layout

```
app.py       — plans, middleware, routes
config.py    — site configuration: shape, limiter (secrets are settings)
models.py    — the organization API key (and nothing else)
metering.py  — the llm_usage token meter and its price list, declared once
seed.py      — three companies, through OrgService
```
