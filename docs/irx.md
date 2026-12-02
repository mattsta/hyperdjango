# IRX: federating marketplace routers

IRX lets one marketplace router sell another's inference offers as its own,
and forward the requests, with the other router's promises, prices and
signatures intact. It lives in `services/marketplace/federation/`. This page
is for the operator who runs a router.

A router that takes part has an **identity** (a host, a signing key), **peers**
(other routers it has agreed to trade with), **export policies** (what each
feed advertises), **imports** (what it takes from a peer, as offers here), and
**settlement** (receipts, statements, reconciliation, credit).

## Identity

| Setting | Meaning |
|---|---|
| `IRX_HOST` | This router's host (`router.example.com`, with a port when not the default). Its router id is `irx:<host>`. Empty: the router takes no part. |
| `IRX_SCHEME` | The scheme its endpoints are published under (`https`). |
| `IRX_NAME`, `IRX_CONTACT` | Shown in the identity document. |

The identity document is served at `GET /.well-known/irx` (public, cached five
minutes): the router id, its keys (JWK, Ed25519), revoked key ids, and its
endpoints (feed, snapshot, quote, inference, requests, statements, wake),
signed by the current key. It is 404 without `IRX_HOST` and 503 with no valid
key.

**Keys** are `hyperdjango.jws` keys ([JWS](jws.md)) of purpose `irx`:
`generate_key("irx", kid, not_before=, expires=, db=)`. The current key
is the unrevoked one valid now with the latest `not_before`.

- **Rotate with overlap.** Generate the successor with a `not_before` in the
  future — longer than `IRX_IDENTITY_MAX_AGE_SECONDS`, so every peer's
  scheduled identity refresh has seen it — and let it take over at that
  instant. A peer that meets an unknown key id fetches the identity again,
  but at most every `IRX_KEY_REFETCH_SECONDS`, so a key used before it was
  published may be refused for that long.
- **Revoke** with `revoke_key(...)`: the identity lists it revoked. Once a
  peer has fetched the identity again, every import it took that was signed
  with that key is withdrawn (`key_revoked`), and its offer closed.

## Peers

A peer row is one other router: its router id (bound to the host its identity
was fetched from), its tier, and the **organization** here that is its traffic
(the requests it forwards here are that organization's; when this router
imports from it, the peer's provider row is under that organization too).

| Tier | What it means here |
|---|---|
| `bilateral` | An agreement signed by both operators (`agreement_ref` at activation). Its attested claims are accepted up to `third_party`; private offers may be exported to it. |
| `community` | A member of a curated community. Its claims are taken as `self`. |
| `public` | Anyone reading the public feed. Its claims are taken as `self`. |

Lifecycle (`irx.manage` permission), every step audited:

```
POST /api/operator/irx/peers                  {base_url, tier, org_id, reason}  → pending
POST /api/operator/irx/peers/{id}/activate    {reason, agreement_ref}           → active
POST /api/operator/irx/peers/{id}/suspend     {reason}                          → suspended
POST /api/operator/irx/peers/{id}/resume      {reason}                          → active
POST /api/operator/irx/peers/{id}/end         {reason}                          → ended (terminal)
POST /api/operator/irx/peers/{id}/refresh                                       (fetch its identity again)
```

Outbound calls to a peer (identity, feed, quote, cancel, receipts, wakes) go
through `hyperdjango.outbound` over the SSRF-pinned connect. Only public
addresses are dialled, except the development settings `IRX_ALLOW_HTTP` and
`IRX_ALLOWED_PRIVATE_NETWORKS`.

## Exporting

An **export policy** says what one feed carries: a peer's (`peer:<id>`) or the
public one.

```
PUT    /api/operator/irx/exports/{public|<peer id>}  {reason, offer_filter, max_hops,
                                                      spot, export_scope,
                                                      include_transit, include_private,
                                                      ad_ttl_hours}
DELETE /api/operator/irx/exports/{public|<peer id>}  {reason}
```

- `offer_filter` is a routing policy (the customer language): for example,
  `{"regions": {"allow": ["eu"]}}` advertises only EU offers.
- An **ad** states exactly what this router bills the peer's organization for
  a request to that offer: the card's customer prices in force, the spot ask
  laid over them, the deployment's promises (each with its attestation,
  evidence and lapse), the hops granted (`max_hops`) and the scope
  (`peer_only`, `peer_and_customers`, `anyone`; a private offer's ad is
  always `peer_only`, so a re-export of it is a route leak everywhere
  downstream). It is signed (`irx-ad+jws`) and expires after `ad_ttl_hours`.
- **Conditions travel.** A card's customer overrides under *platform*
  predicates (a filtered completion billed nothing, say) are stated in the
  ad with the predicate's definition; the importer maps each onto its own
  platform predicate of that code only when the definition is the same, and
  quarantines the ad otherwise. An offer priced by time-of-week cards states
  the card in force and expires at its next change (the next window flip,
  or local midnight). An offer sold under a provider's own predicate is left
  out (`conditional`): no ad can state what it bills.
- Left out, and counted by reason: conditional offers (above), offers selling reserved capacity
  (`reserved`), offers whose deployment declares no promises (`undeclared`),
  private offers unless the policy includes them (only for a bilateral peer),
  a peer's offers unless the policy re-exports (`transit`), and offers the
  filter excludes.
- **Transit.** With `include_transit`, an imported offer is re-exported as a
  *hop* (`irx-hop+jws`) wrapping, unedited, the token received. Its markup is
  the one the import's card was built with (what that card bills); changing
  a peer's import markup re-takes its imports on the next run. It grants one edge fewer, and never outlives the ad inside it. It
  states the policy's `transit_downgrade` (what this router does with the
  prompts it proxies: `training_use`, `prompt_retention`,
  `processing_regions`) where that weakens the ad. A `peer_only` ad is never
  re-exported.
- The feed is a gapless ledger read from a position:
  `GET /irx/v1/feed?after=<seq>&limit=` answers the `entries` past that seq
  and `next_after`, the seq to ask from next (the reader keeps it and never
  moves it back). The ads it carries now are read the same way at
  `GET /irx/v1/snapshot?after=&limit=` (`entries`, `next_after`, and the
  feed's `head`). A feed whose policy ended keeps serving its ledger (its
  withdrawals). A read below the kept ledger (entries are kept 14 days) says
  `reset`, and the reader resyncs from the snapshot. Pages stop at 2 MiB of
  tokens.
- **The public tier.** The public feed may be read without a key. Such a read
  may be kept by a shared cache for `IRX_PUBLIC_CACHE_SECONDS`, and is
  rate-limited to `IRX_PUBLIC_RPM` a minute per client address. A read with a
  key is the caller's own feed and is never cached. Every feed answer varies
  on `Authorization`.

The export job runs every minute (only the models whose inputs moved; hourly
in full) and then **wakes** the readers of the feeds it appended to. A wake
is a signed `irx-wake+jws`, addressed to its reader (`to`), POSTed to their
`wake` endpoint; the reader pulls at once.

## Importing

```
POST /api/operator/irx/peers/{id}/import  {reason, markup_bps, import_key}
PUT  /api/operator/irx/aliases            {peer_id, peer_model, model}
GET  /api/operator/irx/imports?peer=&state=
```

Enabling import makes the peer a provider here (`kind=peer`) under a spread
contract. `import_key` is the key the peer issued this router (an
organization key there). `markup_bps` is this router's margin.

The import job first expires imports whose end passed and withdraws imports
any layer of which was signed with a key since revoked or no longer
published (the origin's too), then pulls every imported peer's feed each
minute (and on a wake) — each peer on its own, at most
`IRX_IMPORT_MAX_PAGES` pages a run. An event that raises anything is
refused (`internal`, logged) and the feed moves on; a peer that fails is
counted and named.
Each event's token is unwrapped from the outside in: every layer is verified
with its own router's keys (a remote router's are fetched from its own
identity, never from a transit). The token is refused by name for a loop, a
hop limit passed, an extended expiry, an attribute upgrade or a route leak.
It is then mapped (the model by alias or catalog slug, the mode, tier,
metrics and regions) and becomes a listing, deployment, declared promises
and offer here:

- **Price.** The peer is owed the origin's price with every hop's markup
  applied in path order, rounded to the ledger's scale after each — exactly
  what each transit's card bills; the customer pays that × (1 +
  `markup_bps`). Spot ticks are posted on the imported offer the same way.
  An older version of an ad (a lower origin seq) is ignored whoever carries
  it.
- **Promises.** The origin's promises, weakened by every hop's downgrade. A
  claim a hop touched is `self`; the rest keep their attestation up to the
  peer tier's cap, until their stated lapse.
- **States.** `active`, `quarantined` (unmapped: add an alias and it is
  re-imported; or refused by this router's own verbs), `refused` (signature,
  bounds, clock, expiry, chain refusals, `peer_cap`), `withdrawn`, `expired`.
  `IRX_MAX_ADS_PER_PEER` caps one peer's active imports.

## Forwarding

A request routed to an imported offer is sent to the peer's inference
endpoint with the key the peer issued this router, never the customer's, and:

| Header | Value |
|---|---|
| `IRX-Request-Id` | this router's request uid (the settlement join) |
| `IRX-Path` | the routers the request passed, ending with this one |
| `IRX-Hop-Limit` | how many more times the peer may forward it |
| `IRX-Deadline` | when the answer is due; each hop forwards its own less `IRX_HOP_OVERHEAD_MS`, and every wait is bounded by it |
| `IRX-Offer-Ref` | the peer's own offer (strict: served or refused) |
| `IRX-Price-Lock` | the peer's price lock, when the offer sells at a spot ask (from its `POST /irx/v1/quote`) |
| `Idempotency-Key` | `irx:<router>:<uid>:<attempt>`: one generation per key |

A request to an offer sold at a spot ask goes only under the peer's lock on
the prices this router owes it; no lock, a lock at other prices, or no time
left before the deadline to ask for one, and the attempt falls back instead.

A router receiving them from an active peer's organization refuses a loop
(508), a passed deadline (504) or a reused key (409), routes only to the
pinned offer, and serves locally when no hop is left. A call the accept
refuses frees its key for the retry. A request given up (the
client left, the deadline passed) is cancelled at the peer with a signed
`POST /irx/v1/cancel`.

## Settlement

- **Receipts.** The serving router signs an `irx-usage+jws` receipt of the
  usage it took, carried in the answer; the consumer keeps it as evidence
  (its own trailer holds the same numbers). A later correction at the peer
  is pushed as a `final` receipt to `POST /irx/v1/receipts`, once per new
  final usage: the consumer takes it as the peer provider's report (final
  before the report deadline, disputed after) and answers 202, or 409 when
  refused. A pushed receipt that does not verify is 401 and leaves nothing.
- **The invariant.** Per request, what this router owes the peer's provider
  equals what the peer's statement says this router's organization owes it.
  Each router keeps its own balanced journal.
- **Statements.** `GET /irx/v1/statements/{currency}/{period}` (a closed
  period): the peer's lines, each request it forwarded and its net
  receivable, signed (`irx-statement+jws`), a listing in request order —
  the lines under `results`, `?cursor=` the previous page's `next_cursor`
  (opaque, signed for that peer, currency and period; null on the last).
- **Reconciliation.** `POST /api/operator/irx/peers/{id}/reconcile
  {currency, period}` (and daily for the latest closed period) compares the
  peer's statements of the period and its neighbours with what this router
  owes. Findings: `missing_at_peer`, `missing_here`, `amount_mismatch`. The
  close here never waits on them; the peering contract's dispute reserve
  holds the money.
- **Credit.** `PUT /api/operator/irx/peers/{id}/credit {currency, limit,
  reason}` sets how much this router may owe a peer (what was prepaid there).
  What it owes is its payable to the peer's provider (and reserve), kept by
  the journals' triggers. Once reached, that peer's offers leave every route,
  and a request only it could serve is refused `peer_credit` (409).

## Settings

| Setting | Default | Meaning |
|---|---|---|
| `IRX_HOST` | "" | this router's host (empty: not a router) |
| `IRX_SCHEME` | `https` | the scheme its endpoints are published under |
| `IRX_ALLOW_HTTP`, `IRX_ALLOWED_PRIVATE_NETWORKS` | off | development only: dial `http` and private networks |
| `IRX_FETCH_TIMEOUT_MS`, `IRX_IDENTITY_MAX_BYTES` | 10 s, 64 KiB | bounds of an identity fetch |
| `IRX_IDENTITY_MAX_AGE_SECONDS` | 3600 | how old a peer's identity may grow before the job fetches it again |
| `IRX_KEY_REFETCH_SECONDS` | 60 | the least time between two refetches on an unknown key |
| `IRX_MAX_ADS_PER_PEER` | 5000 | active imports from one peer |
| `IRX_IMPORT_PAGE`, `IRX_FEED_MAX_BYTES` | 200, 4 MiB | one feed read |
| `IRX_IMPORT_MAX_PAGES` | 20 | feed or snapshot pages one run reads from one peer |
| `IRX_REMOTE_FETCH_BUDGET` | 8 | remote routers' identities one pull may fetch |
| `IRX_HOP_OVERHEAD_MS` | 250 | what a hop keeps of a forwarded deadline |
| `IRX_QUOTE_TIMEOUT_MS` | 2000 | how long a peer's price lock is waited for before a call through its spot offer goes elsewhere (at most half the time left to the deadline) |
| `MARKETPLACE_IRX_JOBS` | on | whether this process runs the jobs below and pulls a peer on its wake (a wake still answers 202, `{"queued": false}`); off where they run elsewhere |
| `IRX_PUBLIC_RPM` | 120 | anonymous public-feed reads a minute per address |
| `IRX_PUBLIC_CACHE_SECONDS` | 30 | how long a shared cache may keep a public-feed read |

## Jobs

| Job | Every | Does |
|---|---|---|
| `marketplace.irx_identities` | 5 min | fetches stale peer identities again |
| `marketplace.irx_exports` | 1 min | appends to every feed in force, then wakes the readers |
| `marketplace.irx_exports_full` | 1 h | the full export pass |
| `marketplace.irx_imports` | 1 min | pulls every imported peer, withdraws imports signed with revoked keys, expires the rest, prunes forwarded-request rows past 100 days |
| `marketplace.irx_receipts` | 1 min | pushes final receipts of changed usage |
| `marketplace.irx_reconcile` | daily | reconciles the latest closed period with every imported peer |

## Doctor and metrics

`hyper doctor` (category `marketplace`):

| Check | Says |
|---|---|
| `irx_peer_identity` | WARN: a live peer whose identity is stale, or an active peer with no valid key |
| `irx_signing_key` | FAIL: this router has no valid signing key; WARN: it expires within a week with no successor published |
| `irx_import_lag` | WARN: an imported peer's feed unread for ten minutes |
| `irx_quarantined` | WARN: ads quarantined for over an hour (an alias is wanted) |
| `irx_peer_credit` | WARN: a peer credit line owed at 80% or past |
| `irx_reconcile_findings` | WARN: the latest reconciled period disagrees with a peer's statement |
| `irx_receipts` | WARN: receipts relayed with a peer's answer in the last day did not verify |
| `irx_payable_drift` | FAIL: a payable balance differs from its lines |

Metrics (`hyperdjango_marketplace_irx_…`): `identity_fetches_total{result}`,
`key_refetches_total{kind, result}`, `import_failures_total{reason}`,
`export_entries_total{kind}`, `export_left_out_total{reason}`,
`export_skipped_total{reason}`,
`imports_total{result}`, `import_refusals_total{reason}` (loops, hop limits,
leaks, signatures …), `import_ticks_total{result}`, `import_lag_seconds`,
`peers{state}`, `forwarded_total{direction, result}`,
`receipts_total{direction, result}`, `reconcile_findings_total{kind}`,
`wakes_total{direction, result}`.

## Security

- Every outbound URL is resolved and pinned under the IRX target policy:
  public addresses only, and endpoints must share the router's host and
  scheme. A router on an ad's path that is not a peer is fetched on the
  default https port only; a failed fetch is not tried again for
  `IRX_KEY_REFETCH_SECONDS`.
- Nothing is trusted unsigned. Ads, hops, withdrawals, wakes, cancels,
  receipts and statements are compact JWS (EdDSA over RFC 8785 JSON), each
  verified with the signing router's own keys.
- Loops, hop limits, extended expiries, attribute upgrades and route leaks
  are refused where the ad arrives. Loops and deadlines are also refused
  where a request arrives.
- All input is hostile. Tokens, ads, feeds, headers and receipts are bounded
  and parsed strictly (a repeated JSON member is refused). A refused or
  quarantined ad never wedges the feed behind it.
- The customer's identity never crosses a hop. The peer sees this router's
  organization and a random request id.
