# One-time links

`hyperdjango.onetime` is a signed, expiring, single-use credential for one
action. It is the "acknowledge" link in a page, opened from a phone with no
session, or the "confirm" link in an email. A link works once, for the
person it was minted for, for the action it names, until it expires. A
replayed or forged link does nothing.

## Declare a purpose

```python
from datetime import timedelta
from hyperdjango.onetime import LinkPurpose, register_link_purpose

register_link_purpose(
    LinkPurpose(
        "pager.incident", frozenset({"ack", "resolve"}), ttl=timedelta(hours=24)
    )
)
```

The purpose's signing engine is derived once from the deployment's session
secrets for that purpose (`derived_token_engine(SESSION_SECRETS,
"onetime:<purpose>")`). Rotating `SESSION_SIGNING_KEYS` therefore rotates it,
and no two purposes' tokens verify alike.

## Mint, peek, consume

```python
from hyperdjango.audit import EntityRef
from hyperdjango.onetime import LinkRefused, consume, mint, peek

token = await mint(
    "pager.incident", EntityRef("incident", 42), user_id=tom.id, action="ack", db=db
)  # put it in the URL

link = await peek("pager.incident", token, db=db)  # what it would do; not spent
link = await consume("pager.incident", token, db=db)  # spent: exactly one caller
```

`mint` writes a `OneTimeLink` row and returns the token. The row holds:

- the SHA-256 of a 256-bit random reference (the reference itself is never
  stored);
- the subject;
- the user;
- the action;
- `expires_at`;
- the tenant it was minted in, as its four columns (`tenant_kind`,
  `tenant_id`, `tenant_hierarchy`, `tenant_slug` —
  `hyperdjango.tenancy.TenantColumns`; kind and id NULL together by CHECK).

`consume` spends the link with one conditional UPDATE: not yet consumed and
not expired. Two clicks, or two servers, never both act.

`peek` is for the page a link opens, which shows what it will do before the
holder confirms.

A link that does nothing raises `LinkRefused` with its `reason`:

| Reason | When |
| --- | --- |
| `FORGED` | The token was not signed for this purpose. Refused before any database read. |
| `UNKNOWN` | Signed, but names no link. |
| `EXPIRED` | Past `expires_at`. |
| `USED` | Already consumed. |

Expiry is judged by the platform clock (`at=`, default `utc_now()`) against
the row, never by a token TTL.

An action taken through a link is audited as `Actor(link.user_id,
ActorVia.LINK)`. A link minted inside a tenant carries it back as
`link.tenant` (a `TenantRef`, `None` for a link minted in none), so the
handler acts in that tenant. Check its kind before reading the id as one:
an organization's id and a plain tenant's are different id spaces, and
`link.tenant.is_organization` is what says the id names an organization.

Expired rows are deleted by the [retention sweep](retention.md) 30 days after they expire.
