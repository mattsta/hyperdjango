# HyperAI — organization-owned AI chat, metered and priced

An AI chat product whose customer is an **organization**: it owns the API keys,
the conversations, the monthly token allowance and the bill, and its members
share all four. Everything organizational comes from `hyperdjango.orgs` through
one `install_organizations` call; what is left in the service is the product —
threads, SSE streaming, and an OpenAI-compatible endpoint.

## What it demonstrates

| Claim                                 | How                                                                                                                                                                                                                                                                                          |
| ------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Keys belong to an organization        | `APIKey(OrgAPIKeyMixin, IDMixin, TimestampMixin, Model)`, verified by `OrgAPIKeyAuth`, which the installer wires. A key names its organization; no header can move it to another.                                                                                                            |
| Isolation is structural, not checked  | `Conversation` and `Message` are `TenantMixin` rows. Another organization's thread is not "refused", it is not in the result set. The only per-member filter left is `created_by_user_id`, which is a product rule about whose chats you see.                                                |
| A plan is a code object, not a column | `PlanRegistry` with `trial` / `free` / `pro` / `enterprise`. A plan carries seats, entitlements, a **metered** token allowance and a rate tier.                                                                                                                                              |
| Allowances are enforced by metering   | The allowance is a `Limit(meter="llm_usage", dimension="tokens")`, projected onto the organization's meter account by `set_plan`. `MeterEngine.check_quota` walks the account's ancestors, so one member's spend counts against the organization's cap and the next member is refused by it. |
| Usage rolls up                        | Every completion is recorded against `resolve_account(request)` — `user:{uid}:org:{oid}` — whose parent is `org:{oid}`. `org_usage` and `member_usage_breakdown` read the total and the split.                                                                                               |
| Money is exact and unstored           | `services/hyperai/metering.py` holds a `PriceList` of per-million `Decimal` prices over the platform `TokenMeter`. A cost is computed at read time by `PriceList.cost`, exact, and rounded once for display. There is no cents column anywhere.               |
| Rate limits come from the plan        | `TieredRateLimitMiddleware(tier_resolver=make_plan_tier_resolver(PLANS))`. The plan's `rate_tier` decides the bucket; no group is consulted.                                                                                                                                                 |
| Entitlements gate features            | Minting a key requires the `api_keys` entitlement, which `trial` does not grant.                                                                                                                                                                                                             |

## Plans

| Plan             | Seats     | Tokens / month | Rate tier    | Includes                       |
| ---------------- | --------- | -------------- | ------------ | ------------------------------ |
| `trial`          | 1         | 1,000          | `free`       | —                              |
| `free` (default) | 3         | 50,000         | `free`       | `api_keys`                     |
| `pro`            | 10        | 1,000,000      | `pro`        | `api_keys`, `priority_support` |
| `enterprise`     | unlimited | unlimited      | `enterprise` | `api_keys`, `priority_support` |

Request-rate limits per tier are configuration (`HYPERAI_RATE_LIMIT_FREE` and
friends), not part of the plan: a deployment tunes throughput without redefining
what a subscription is worth.

## Product shape

`HYPERAI_MEMBERSHIP` picks it, and nothing outside `config.py` branches on it:

- `multi` (default) — a developer account is global, gets a personal
  organization at sign-up, and may belong to the organizations it works for,
  switching between them. Keys, threads, allowance and bill differ in each.
- `single` — an organization-first product: invitation only, one organization
  per account, no switching.

## Setup

```bash
uv run hyper service run hyperai     # setup + seed + serve on the registry port
```

The seed creates `demo-labs` (plan `pro`, with `demo` and `teammate` sharing one
allowance) and `solo` (plan `trial`). Passwords come from `seed_password()` —
read the log lines it prints.

## Accounts

Accounts are platform users (`hyper_users`); there is no service user table.
`/login`, `/register`, `/logout` and `/password` are the platform's
`mount_account_routes` rendered over this service's `login.html`,
`register.html` and `password.html`: the sign-in lockout is counted before any
password is checked, the configured password policy is the only password rule
(the registration body adds only this product's username pattern and a
required email), a failed sign-in is in the security log, and a password
change proves the current password and ends the account's other sessions.
Every page renders through `app.render(..., request=)`, so the signed-in user
and the CSRF token its forms echo come from the context processors; the
organization, plan and sidebar threads are the handler's own context.

API-key signing keys are derived from the deployment's secrets
(`API_KEY_SECRETS`, else `SECRET_KEY`) by `api_key_signing_keys`; nothing in
this repository signs them. The meter engine is installed with
`set_meter_engine`.

## API

`$BASE` in the examples is the URL `uv run hyper service run hyperai` prints
(the port is the service registry's: `uv run hyper service info hyperai`):

```bash
export BASE=http://127.0.0.1:<port>
```

Authenticate with an organization key or a session cookie:

```
Authorization: Bearer sk_org_<key>
```

Keys are minted from the Account page, or through the framework's own route:

```bash
curl -X POST $BASE/api/orgs/demo-labs/keys \
  -H "Content-Type: application/json" -b cookies.txt \
  -d '{"name": "ci", "scopes": "*"}'
```

### Chat completions

```bash
curl -N $BASE/api/v1/chat/completions \
  -H "Authorization: Bearer sk_org_YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "hyper-4",
       "messages": [{"role": "user", "content": "Explain SSE streaming"}],
       "stream": true}'
```

Streaming yields OpenAI-shaped `chat.completion.chunk` events and a final
`[DONE]`; `"stream": false` returns one `chat.completion` object with a `usage`
block. Both record `requests`, `tokens_in`, `tokens_out` and `tokens` on the
`llm_usage` meter, and both are refused with **429** once the organization's
allowance is spent.

### Usage and cost

```bash
curl $BASE/api/v1/usage -H "Authorization: Bearer sk_org_YOUR_KEY"
```

```json
{
  "org_id": 4, "plan": "pro", "token_limit": 1000000,
  "totals": {"requests": 3, "tokens_in": 1000, "tokens_out": 412, "tokens": 1412},
  "cost": {"currency": "USD", "amount": "0.000918", "display": "0.00",
           "lines": [{"dimension": "tokens_in", "quantity": "1000",
                      "unit_price": "3E-7", "amount": "0.0003"}]},
  "members": [{"user_id": 2, "username": "demo", "tokens": 1412, "cost": {...}}]
}
```

`amount` is the exact unrounded `Decimal` as a string; `display` is the same
value rounded once, for a screen. 1,000 input tokens at 0.30 per million is
`0.0003`, to the digit — a claim the e2e suite asserts literally.

### Prices

| Dimension    | Price              |
| ------------ | ------------------ |
| `tokens_in`  | 0.30 per 1M tokens |
| `tokens_out` | 1.50 per 1M tokens |

`tokens` is deliberately unpriced: it is the sum of the two, and rating it too
would bill every token twice. It exists because a quota caps one dimension.

## Using the OpenAI Python client

```python
import os

from openai import OpenAI

client = OpenAI(api_key="sk_org_YOUR_KEY", base_url=os.environ["BASE"] + "/api/v1")
stream = client.chat.completions.create(
    model="hyper-4",
    messages=[{"role": "user", "content": "What is HyperDjango?"}],
    stream=True,
)
for chunk in stream:
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="")
```

## Admin

`/admin/` carries the organization views the installer registers — organizations,
memberships, subscriptions, invitations and API keys — plus this service's own
`Conversation` and `Message`.

## Layout

```
app.py        — plans, middleware, routes, the OpenAI endpoint
config.py     — site configuration: shape, rate tiers (secrets are settings)
models.py     — Conversation, Message, APIKey (all organization-owned)
metering.py   — the llm_usage token meter and its price list, declared once
seed.py       — two organizations, three people, through OrgService
templates/    — dark sidebar, chat, account (keys, plans, usage, cost)
```

AI responses are simulated, so the service is self-contained; the streaming,
metering and billing paths are exactly what a real model call would use.
