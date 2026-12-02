# Marketplace — an LLM inference marketplace, steps 1–10

Customers buy a **catalog model** in a **fulfillment mode** and a **service
tier**; they never buy a provider. Providers publish **listings** onto that
catalog and make them buyable with **offers**: a listing, in one mode and tier,
for a span of time, priced by rate cards attached to the offer.

```
catalog model (meta-llama/llama-3.1-70b)
    ▲
    │ listing (acme serves it, fp8, us-east)
    │   └── offer: realtime × standard × predicate "any", [valid_from, valid_until)
    │         ├── rate card "peak"      — weekdays 09:00–17:00 New York
    │         └── rate card "off-peak"  — every other minute of the week
    │
offer index ── (model, mode, tier, instant) → the live offers
```

This is steps 1–10 of the marketplace architecture. Step 1: catalog,
listings, deployments, offers, one rate card set per offer, and the routing
index. Step 2: requests accepted by an organization key, a snapshot that
freezes what each request was sold under, usage reported by the router, and a
rater. Step 3: three parties on every dollar — contracts carrying the
platform's take, the provider's side of a card, and balanced double-entry
lines per request (customer receivable = provider payable + platform revenue).
Step 4: the metric catalog, phased predicates — ONE matcher deciding which
offer applies, who may buy it and which price row applies — and the
quarantine of metric codes the catalog does not know. Step 5: the settlement
clock — the provider's own usage report supersedes the provisional trailer
until a deadline the contract sets, a scheduled job makes usage final at it,
and a report after it opens an issue the operator decides. Step 6: batch
jobs — a batch is sold on a second offer of a listing, in the batch mode,
with its own card; each item is a request frozen at submission, completed by
usage or expired at the job's window billed nothing; the job's state is
derived from its items; batch items spend a quota pool of their own. Step 7:
quota plans put in force per organization, key, listing or offer and admitted
in one decision (a 429 names the most specific full bucket), reserved
concurrency sold as a deployment's declared seats and billed on the offer's
card, and realtime requests that never report failing at their deadline.
Step 8: funded discounts — promotions (percent or fixed, scoped to an offer,
a listing and/or a customer, for a span of time, stacking by stated rules)
and customer riders whose terms fund a discount, each funded by the platform
(`promo_expense`) or the provider (it is owed less), frozen on the snapshot
at accept; the take on the list or the discounted amount; a batch job's
settlement announced to the customer's webhook endpoints. Step 9:
settlement — issues any party opens on its own request, batch or statement
line, moved by one decider per move, escalated at an answer deadline and
announced to both parties; monthly settlement periods per currency closed by
the operator into dual statements (customers' invoices, providers'
settlements, the platform's book) from the same lines, reconciled to zero and
append-only; and a contract's dispute reserve held at a close and released by
postings once the period's dispute window has ended. And across them: rate
cards are uniform lists of per-metric prices in any unit of the metric's
dimension, with a billing granularity — tokens are ordinary metrics (input,
cached input, content and reasoning output each at its own price), beside
characters, seconds of audio and the router's measured request time — each
its own rated line, spread-checked, discounted and stated per metric; and a
quarantined metric
code the operator maps into the catalog re-rates every request that carried
it, each on its frozen card. Step 10: a provider and customer portal —
server-rendered pages on the same tables and verbs, organization-scoped — and
the architecture's ten fixtures kept as one named e2e file.

```
key ──accept──▶ request + SNAPSHOT (offer, listing, deployment, mode, tier,
                   │                card, CONTRACT)  append-only; frozen at accept
router ──usage──▶ usage record (estimate / trailer) + metric rows
                   │  one transaction: usage + rating job row
                   ▼
            rater (job queue)
              estimate only ──▶ HOLD (interval, no ledger line)
              billable      ──▶ frozen card × frozen contract
                                  ├─ debit  customer_receivable   c
                                  ├─ credit provider_payable      c − take
                                  └─ credit platform_revenue      take
                                balance held at COMMIT by the database;
                                re-rating = reversal + new lines; closes the hold
```

### Three parties, one balanced set

For each priced metric the customer's receivable is debited `c`, the
customer's price row × the quantity (exactly the quote), at ledger scale. The
frozen contract then splits it:

- **take contract** (`take_bps` set): platform revenue `t = quantize(c ×
  take_bps / 10000)` (half-even, once) and provider payable `c − t`. Both
  amounts are at ledger scale, so the subtraction is exact and the three lines
  balance by construction — the provider takes the rounding remainder.
- **spread contract** (`take_bps` null): the provider is owed its own price
  rows (`party = provider` on the card) and the platform keeps `c − p`. A
  customer paying less than the provider is owed is expressible only as a
  FUNDED discount (step 8, below: the platform's share is `promo_expense`);
  a card whose own list prices would owe the provider more than the
  customer pays is **never sold**: `market.spread_shortfalls` finds
  every such (customer row, provider row) pair the one matcher can select
  together — a card with no provider prices, a provider price above the
  customer's, a customer-only override with no provider counterpart — and
  publish refuses such a card's provider prices (400), signing refuses a
  spread contract over an offer it could not rate (400), and accept refuses
  the combination a second writer could still make (409, `UnratableSale`).
  The rater keeps its own guard — **`UnbalancedLedger`** after reading the
  request's whole ledger back inside the rating transaction; nothing commits
  — and a refusal it will always give (`RatingRefused`, `UnbalancedLedger`)
  is held as an `unratable` issue for the operator instead of retried into a
  dead letter and the rating queue's circuit.

The architecture's worked example is seeded (globex's mistral listing: 3 / 15
per million for the customer, 2.70 / 13.50 provider list, a 550 bps listing
contract): 10,000 in and 2,800 out rate to receivable **0.072**, provider
payable **0.06804**, platform revenue **0.00396**.

Contracts are an `IntervalLedgerMixin` table keyed by `scope`
(`platform`, `provider:<id>`, `listing:<id>`, `customer:<org>:listing:<id>`):
one version at a time per scope, new terms are a new version from now or
later (never back-dated), and accept resolves the most specific scope in force
— customer rider, listing, provider, platform default — onto the snapshot.

### Step 4 — one matcher, two phases

A **predicate** (`mkt_predicates`, append-only) is every condition the
marketplace decides with: catalog anchors (listing, model, mode, tier), a
weekly window, a declared input-token range, attribute facts
(`{"finish_reason": ["content_filter"]}`), a customer allow / deny list, and
a priority. Its **phase** says when it can be decided: `input` from what is
known at accept, `output` only from what the trailer reports, `either` from
both. A code is its owner's own: the key is `(owner_provider_id, code)`
with NULLs colliding (`Unique(..., nulls_distinct=False)`), so the
platform's `any` is one row however many writers ensure it, a provider
taking its own code twice is refused, and another provider's codes are
never refused or disclosed. `services/marketplace/policy.py` holds the ONE matcher
(`CompiledPredicate.matches`); three decisions call it and nothing else:

| Decision                  | Where                                                    | Phase                                                   |
| ------------------------- | -------------------------------------------------------- | ------------------------------------------------------- |
| which offer applies       | the offer key `(listing, mode, tier, predicate)`          | input — `any`, or e.g. `reasoning_effort = high`        |
| who may buy it            | `mkt_access_rules` (predicate + allow/deny, in time)      | input — deny wins; allow rules make an offer private    |
| which price row applies   | a card's rows, each under a predicate (`any` = base)      | input at accept; output only when the rater prices      |

An output-phase predicate never matches before the output exists, so it can
never choose an offer, gate access or reach a quote. The rater asks the same
matcher with the snapshot's frozen input facts plus the usage record's output
facts — the architecture's "don't bill filtered output" is an output-phase
price row at zero, not a flag. A refused customer gets a 403 whose
`errors.access` carries the reason code (`not_allowlisted`,
`denied_by_rule`).

The **metric catalog** (`mkt_metrics`, append-only) says what each code is: a
quantity (a usage metric) or a flag / enum / band (a fact); when it is known;
billable; matchable; and who may assert it (`asserted_by`: router, provider
or either — `finish_reason` and `safety_verdict` are the router's). A report's
codes resolve against it: known quantities are usage metrics, known output
facts go on the record, and **every code that cannot be recorded as reported
is quarantined** in `mkt_unmapped_metrics` with what was reported and why
(`unknown`, `wrong_kind` — a quantity sent as a fact or the reverse,
`input_fact` — declared at accept, never reported after, `not_reporter` — a
provider reporting a router-only fact) — written once with its record (a
replay adds nothing), never dropped, never blocking the known meters, which
still rate. The operator reads it at `GET /api/unmapped` (platform permission
`metric.review`). Only a malformed body is refused 400: a code too long to be
one, a value too long to store, a negative quantity or one past
`QUANTITY_MAX`, a code sent both ways. A replay is compared with the report
as SENT, recorded and quarantined codes together, so a code added to the
catalog since does not turn an exact replay into a 409. The rater prices
with the router trailer's facts overlaid by the usage's own, so a provider's
report can never replace the router's `finish_reason`.

**Built once.** Windows, predicates, cards and prices are append-only and
written in their creation transaction, so the objects a quote builds from
them — each `WeeklyWindow`, each compiled predicate, each offer's loaded cards
with their price lists and its `WindowedChoice` — are kept per immutable id in
the platform's `BuildOnceCache` (lock-free reads, bounded by refusing to store
past the cap, never evicting, so entries are pinned), on the shelf of the
database the rows were read from (`cache.on(db)`): a process reading two
databases builds offer N of each from its own rows
(`scripts/test_marketplace_cards_per_database.py`). Nothing invalidates
them because nothing they came from can change; the offer index and access
rules are read on every quote. `scripts/bench_marketplace_quote.py` measures
the CPU path over 100 windowed offers: 6,976 → 1,005 µs per quote on one
thread (143 → 995 quotes/s), 498 → 2,188 quotes/s on eight.

A slot is never freed (a stored value is pinned), so the caches are sized for
the LIVE set (`OFFER_CARDS_CAPACITY` states the arithmetic): an offer whose
span has ended never takes a slot there, and the e2e proves that closing
offers and loading their cards does not grow the cache. Its built cards go
instead to a small LRU of their own (`market.ENDED_CARDS`, a `LockedBoundedMap`,
`ENDED_CARDS_CAPACITY` = 256 offers, keyed by database and offer id, evicted,
never pinned): an ended offer's in-flight sales are still rated, re-rated and
remapped for weeks, and a republish ends the old offer under them, so each of
those ratings would otherwise read and rebuild the cards again.

Card selection (`LoadedCard.select`, per quote line and per rating) is
measured on one shared card at 1/8/24 threads against the machine's
no-shared-state control by `scripts/bench_marketplace_select.py`. At 24
threads, before → after pinning the matcher's and the card's classes,
keying the chosen rows by one string (not a `(PriceParty, str)` tuple, whose
enum member re-hashes through `Enum.__hash__`), keying kept selections by a
sorted tuple (a stored frozenset's comparison takes its per-object lock) and
pinning a kept selection with its card: no override 95 → 80 M/s (1.06 →
0.95 of control, unchanged path); an override that does not match 2.8 →
17.9 M/s (0.11 → 1.78); one that matches 0.97 → 8.8 M/s (0.26 → 1.48).

### Dated window exceptions — a holiday on a weekly schedule

A window is a weekly pattern, append-only, built once per process by id. A
dated exception (`WindowDay`, an interval ledger keyed by window and local
date) overrides ONE local date in the window's zone — `closed`, `open_extra`
spans on top of the week, or `replace` with exactly the spans given (the
platform's `hyperdjango.windows.WindowException`). A provider sets them for
one or more of its windows on a date together
(`POST /api/provider/window-days`) and ends them together (`…/end`), always
before the date begins in each window's zone — so what a window said for an
instant that has passed never changes. Both verbs lock every listing of the
provider and check every offer (on sale or scheduled) whose cards the windows
choose: its cards must still choose exactly one price at every minute of the
date (a holiday on a peak / off-peak pair closes the peak and opens off-peak
00:00–24:00 in one call; either alone is 400, naming the offer). Publishing
checks a new offer's cards against its windows' upcoming exceptions the same
way, under the listing's lock.

The weekly pattern stays cached; an exception is read fresh for the date an
instant falls on (`services/marketplace/window_days.py`,
`market.dated_windows`): a quote or accept reads the exceptions of the
windows its cards and predicates name (one query, none when no window is
named) and chooses the card and matches predicates by the window as it
stands that date (`OfferCards.card_at`, `RequestFacts.dated`); a rating
does the same for its override and promotion predicates on the request's
priced-at date. Every process sees the one in force; none keeps a stale
copy. The provider page lists each window's exceptions to come with an End
form, and a form sets a date for one window or a pair.

### A card is a list of per-metric prices, in any unit

No metric is special — tokens included. A card is a uniform list of
`prices`, each `{metric, amount, per, unit, granularity?, provider_amount?}`:

- `metric` — a billable quantity of the metric catalog. Every catalog
  quantity is a metric of the platform's catalog (`hyperdjango.metrics_catalog`):
  its adapter says what it counts, its canonical unit, who measures it and
  the sums it is a part of. The seed's catalog: `requests`, `tokens_in`
  (EVERY input token, cached ones included) = `uncached_tokens_in` (the
  remainder, derived) + `cached_tokens_in` + `cache_write_tokens_in`,
  `content_tokens_out`, `reasoning_tokens`, `tokens_out` (= content +
  reasoning — the TOTAL output), `tokens` (= in + out, derived),
  `characters_in/out` and `request_duration` (measured by the router: from
  dispatch to the last token, never the router's own queue),
  `audio_in/out_duration`, `gpu_time`, `images_in/out`, and the service's
  own `web_search` and `tool_calls` (`services/marketplace/metric_adapters.py`).
  A card that prices cache reads prices the uncached input beside them —
  never `tokens_in` (it would bill every cached token twice; publish refuses
  it). `GET /api/metrics` describes each, with the units a price of it may
  be written in.
- `unit` — any registered unit of the metric's dimension (`M_tokens`,
  `K_characters`, `min`, `s`, `ms` …; empty is the canonical unit), `per` a
  whole number of it: "0.30 per 1 M_tokens" and "0.30 per 1,000,000 tokens"
  are the same price. The canonical quantity is converted into it exactly
  (`hyperdjango.units`).
- `granularity` — how ONE request's measured quantity becomes a billable one
  before it is priced: `{increment, unit, minimum, rounding}` (`rounding`
  `up` — every started increment — `down`, `half_even`, `none`). Stored as
  the row's `increment` / `increment_unit` / `minimum` / `rounding`.
- `provider_amount` — the provider's own list for the metric, in the same
  unit, `per` and granularity (both sides bill the same quantity).

The seed shows the shapes: acme's llama per million tokens by window;
acme's `deepseek/deepseek-r1` pricing input 0.55, the visible completion
(`content_tokens_out`) 2.19, the reasoning 2.19 and cached input 0.14 per
million (provider list 0.50 / 2.00 / 2.00 / 0.12); globex's deepseek in the
priority tier with reasoning at HALF the content price (1.00 vs 2.00) and
cached input at a fifth of input; acme's `hexgrad/kokoro-82m` text-to-speech
— characters at 0.015 per 1K, each request rounded UP to a whole thousand,
and audio out at 0.006 per MINUTE billed per started SECOND; globex's
`meta-llama/llama-3.1-405b` priced by GPU-second — the router's measured
`request_duration` at 0.0012 per second, in started 100 ms, at least 1 s a
request.

- **What a card sells is what it names.** Refused at publish (400, by
  name): a code the catalog does not know, a fact, a non-billable code, the
  router's internal processing, a metric named twice, a unit of another
  dimension (tokens per second), a granularity that does not convert, and
  **double billing** — a sum priced beside a part of it: `tokens_out` IS
  content plus reasoning, so a card pricing `tokens_out` and
  `reasoning_tokens` would bill every reasoning token twice; it prices
  `content_tokens_out` + `reasoning_tokens` (each its own price) or
  `tokens_out` alone. A zero amount sells the metric **free, stated**.
- **Unpriced billable is counted, not refused at publish** (A2-16 kept):
  the catalog grows by a row (a quarantined code mapped, §4.1 "extend by
  INSERT") while cards are append-only and frozen on in-flight snapshots, so
  a refusal at publish could only ever bind cards published after the metric
  existed — the counting path must exist anyway; and forcing every text
  card to write `images_out = 0` would make "free" the default by
  boilerplate, the opposite of stating it. A billable metric the frozen card
  does not sell — neither it, nor a sum it is part of, nor its parts — is
  recorded, rated at nothing, listed `unpriced` on the request and counted
  (`…_unpriced_billable_total`). Reasoning tokens on a card pricing
  `tokens_out` are billed within it, never listed.
- **The spread check is per metric** (A2-2): every metric the card sells
  the customer is judged on its own, per canonical unit — a provider price
  above the customer's, or a metric the customer pays for with no provider
  price on a card that states provider prices, is refused at publish, sign
  and accept, naming the metric.
- **Overrides** (predicate rows) price any metric the card sells for the
  party — `amount` per `per` of the base price's unit (the base's own `per`
  when left out), with its granularity; an output-phase customer price may
  lower a base, never raise it (compared per canonical unit, exactly).
- **Usage** is normalised by the platform
  (`metrics_catalog.normalise_usage`): each quantity in its metric's
  reporting unit (`request_duration` in ms, audio in s) or the unit the
  report names (`"units": {"audio_out_duration": "ms"}`), stored as its exact
  CANONICAL quantity (`UsageMetric.quantity`, a decimal), the sums checked
  (parts above their total refused by name) and the ones they imply derived
  wherever usage is read. Who may report what is the adapter's `measured_by`:
  the router states what it measures and relays the provider's counts; a
  provider's report of a metric the router measures (`request_duration`,
  characters) is refused 400 by name; a derived sum or the platform's own
  `requests` is quarantined (`not_reporter`). A report that states a sum
  without its parts to a request whose card prices the parts (`tokens_out`
  alone, to a content/reasoning card) is refused 400 naming them — the
  split is stated, never guessed.
- **The quote** prices what the declaration knows before the call: the one
  request, the declared input tokens, the most output tokens
  (`tokens_out`), every declared input quantity (`quantities`:
  `{"images_in": 3}`, `{"characters_in": 1001}` — a billable catalog
  quantity known at accept, in its reporting unit) and the sums they imply,
  each where the card sells it. A card pricing the parts of a declared sum
  and not the sum (content and reasoning, not `tokens_out`) prices the
  declared most output at the dearest of them — the bound. An output metric
  declared is 400. The snapshot freezes the declared quantities and their
  quoted input lines.
- **The rater** prices every quantity of the usage, stated and implied
  (the one request included), against the frozen card — one line per
  metric, the billed canonical quantity and its unit price, each split three
  ways and balanced (10,000 in, 800 content out, 2,000 reasoning, 5,000
  cached input on the seed's card: **0.012332**, acme owed **0.0110988**
  under its 10 % take). Fixture 2 as written: a report with 2,400 reasoning
  tokens re-rates in one reversal bundle to **0.013208**.
- **Promotions**: a percent promotion naming no `dimension` discounts EVERY
  metric the sale's card sells, each line on its own list amount; one naming
  a metric (a billable catalog quantity — 400 otherwise) discounts that line
  alone, and on a card that does not sell it nothing. A fixed promotion is
  an `amount` per `per` `unit` of its one metric (any unit of its dimension;
  its canonical unit when empty). Reservations are unchanged (seat-hours, no
  promotion).
- **Reserved capacity** stays a price bound to NO metric, by decision: a
  seat-hour is a reservation's term, bought and billed whole at purchase —
  never usage a report states or a meter records — so its row is a plain
  price in hours (unit `h`: one seat held an hour) on the capacity meter.
- **Statements** carry a line per metric (the close groups lines by role,
  party and metric), each quantity with its canonical unit, and reconcile to
  zero with them.

**Metering.** ONE usage meter, `marketplace_usage`, whose dimensions are
metric codes, each recording the metric's CANONICAL quantity
(`MetricAdapter.dimension_spec()`) — the one request, input and output
tokens, reasoning, seconds of audio, characters, request time … every
quantity a request's final usage states or implies that the customer may be
shown. Declared from the catalog at startup and added on the record path the
first time a code is recorded (`MeterEngine.add_dimensions`: additive, one
statement per new code and none after, no cached engine state dropped;
inside the settling transaction it rolls back with it). Not a meter per
catalog version: a metric's history would be split across meters and every
usage page would union them; dimensions are rows the engine resolves by name,
so a code added in one process is recordable in every other without a
restart. A correction (an accepted issue, a mapping's re-rating) corrects
the event by the metrics that moved; `MeteredUsage.metrics` records what the
page was told, each an exact decimal string.

### A quarantined code mapped into the catalog

`POST /api/metrics/map` (platform permission `metric.map`), once per code,
never changed (409 again): `{code, metric_code}` — the code is another
reporter's name for a catalog quantity (`cached_tokens` → `cached_tokens_in`)
— or `{code, define: {direction, unit, billable}}` — the code becomes a
catalog quantity of its own, `unit` a registered unit its reports are stated
in (its dimension is what the metric counts), registered as a platform metric
adapter measured by the provider (every process registers it from its row the
first time it reads it). Refused 400 by name: a code the catalog knows, a
code never quarantined as a quantity, a target that is not a quantity, a
target derived from others or measured by the platform, internal processing
either way, an unknown unit, both or neither. A quarantined quantity keeps
the unit its report named; when a mapping reads it as the metric and it is
not one (a unit of another dimension, parts above the total the usage
states) the request's outcome is `refused` and the code stays quarantined.

From the commit on, a report's quantity under the code is recorded as the
metric (`UsageMetric.reported_as` remembers what was sent, so a replay is
compared with the report as SENT); a report stating the metric AND its mapped
code has the code quarantined `duplicate`. In the same transaction the
mapping enqueues its re-rating (a `RemapMetric` job on the rating
queue, keyset-paged by request, a 45 s budget, a continuation when it runs
out): each request whose billable usage carried the code in quarantine is
decided ONCE under its lock (`MetricRemap`, one row per request) against its
FROZEN card:

| Outcome | When | What happens |
| --- | --- | --- |
| `rerated` | the frozen card sells the metric | an `adjustment` usage record (the usage's metrics + the mapped quantity, its facts and remaining quarantine) replaces the usage — final when it was final (the usage page corrected via `reports.meter_or_correct`), else provisional (the settlement clock goes on: a provider report before the deadline still supersedes it); the rater writes one reversal bundle, balanced, in the period open now — a closed period's request gets adjustment lines in the next (M9) |
| `unpriced` | the frozen card does not sell it | the mapping is recorded for the request and **nothing changes**: it was sold on a card that did not sell the metric, and a card is never re-read as another. A code mapped by DEFINING it is always this: no card could have priced a code the catalog did not know when it was published |
| `duplicate` | the usage states the metric itself | nothing changes (one meter is not counted twice) |
| `not_billed` | the record that carried the code is no longer the billable usage | nothing changes |

`GET /api/metrics/mappings` shows each mapping and its outcomes so far;
`/api/unmapped` names what each code is now mapped to. The e2e
(`scripts/test_e2e_marketplace_metrics.py`) races a request's re-rating
against its provider report with both in flight (`_marketplace_race`): the
report is the one final usage whoever wins, priced once. The doctor's
`remap_backlog` WARNs when a mapping has waited past the grace to reach a
request.

### One disclosure rule

What an organization is shown about an offer follows one rule
(`policy.may_disclose`, applied by `market.disclosed_to`): **an offer is
disclosed to its own provider, and to a customer some request of which could
buy it.** It is hidden from a customer when a deny rule refuses that customer
whatever it sends (the rule's predicate has no condition but the customer
lists, and they take the customer in), or when the offer has allow rules and
none of their customer lists takes the customer in. Every other condition — a
window, a declared fact, a token range — says which requests, not who, so an
offer refused to one request of a customer that may buy it otherwise stays
visible, and that request's 403 names its reason code.

The rule is applied everywhere an offer can be seen: `GET /api/offers`
lists only disclosed offers, `GET /api/offers/{id}` answers 404 for an
undisclosed one (the answer for no offer at all), a quote prices only the
offers access allows (a stricter, per-request answer: whenever disclosure
says no, access refuses every request), and an accept reports a 403 with
reason codes only for disclosed offers — a customer refused only by offers it
may not know of is told nothing is on sale (409). Globex's priority mistral
offer is private to umbrella: listed to umbrella and to globex, never to
initech.

The same holds between providers: a provider naming a listing, deployment
or offer of another provider — to close it, guard it, move its state, add a
deployment, declare capacity, a predicate's `listing_id`, a promotion's
scope, a usage report on its request — gets the 404 of one that does not
exist (`market.owned_listing` / `owned_offer`, `capacity.owned_deployment`).
Ids are sequential, so "not yours" answered differently from
"absent" would let any provider enumerate its competitors' catalog.

### Step 5 — the settlement clock

```
router ──trailer──▶ usage (provisional) ──rater──▶ lines L1
provider ──report──▶ before report_due_at, usage not final:
  (reporter key,        report FINAL, trailer SUPERSEDED, usage metered,
   own listings only)   rater: one rating = reverse L1 + write L2 (report wins)
                     ▶ after it, or once final:
                        report DISPUTED + issue OPEN; lines unchanged
finalize job ──every minute──▶ due requests: best usage FINAL, the rest
                               SUPERSEDED, usage metered (no re-rating)
operator ──accept──▶ adjustment usage (FINAL) ──rater──▶ reverse + replace
         ──reject──▶ disputed report SUPERSEDED; lines unchanged
```

- **Where the deadline lives.** `Contract.report_deadline` (24 hours unless
  the operator signs otherwise, `report_deadline_seconds` on
  `POST /api/contracts`, between a minute and 90 days). It is a contract term
  because the contract is what a request freezes at accept: the snapshot
  records the instant it falls on (`report_due_at` = accept +
  `report_deadline`), so nothing edited later moves an in-flight request's
  deadline. The listing's former `report_deadline` column is gone — one
  authority.
- **Provider reports** (`POST /api/provider/reports`, an organization key
  minted by a member holding the `reporter` role, permission `usage.report`):
  idempotent by the provider's `generation_id` (key
  `provider:{provider}:{generation}`; the same report again is 200
  `duplicate`, the same id with different numbers 409). A request sold on
  another provider's listing is the 404 of a request that does not exist
  (request ids must not tell a competitor's sale from no sale); a metric the
  router or the platform measures (`request_duration`, `characters_in`) is
  refused 400 by name — never the provider's to state.
- **Fixture 2** (trailer then report with different reasoning counts): the
  worked example's trailer (10,000 in, 2,800 out of which 2,000 reasoning —
  `tokens_out` is the total, which this card prices) rates 0.072; globex
  reports 2,400 reasoning (3,200 out) before the
  deadline; the rater writes ONE rating that reverses all six lines and
  writes six new — receivable **0.078** = payable **0.07371** + revenue
  **0.00429**.
- **Finality** (`UsageRecord.finality`, provisional → final | superseded |
  disputed) moves only in `services.marketplace.reports` — a column-scoped
  write authority, so the ORM's set-based writers refuse it elsewhere. The
  finalize job (`marketplace.finalize_usage`, a schedule every minute on the
  service's sweep job queue, fired once per tick across processes) reads one
  index range (`finality`,
  `report_due_at`) and settles each due request under the request's lock —
  the rater's lock — so a report, the job, an issue decision and a rating
  never interleave. Finality changes no price, so the job re-rates nothing.
- **Fixture 3** (report after the deadline): the report is kept `disputed`
  and an issue is opened (`opened_by = provider`, `kind = late_report`); the
  customer's lines do not move and the rater run again writes nothing. The
  operator (platform permission `issue.resolve` — never a party) accepts at
  `POST /api/issues/{uid}/accept`: an `adjustment` usage record (key
  `{issue}:adj:1`, final, outranking every report) carries the report's
  numbers, everything it corrects is superseded, and the rater reverses and
  replaces the lines in one rating. `…/reject` supersedes the report and the
  lines stay.
- **Issues** are `mkt_issues` (append-only: what is disputed) and
  `mkt_issue_states`, an **interval ledger** keyed by the issue: one state at
  a time is the database's exclusion constraint, a decision ends `open` and
  begins `accepted`/`rejected` at one instant under the issue's lock, and
  every state stays with who set it, why and — for an acceptance — the
  adjustment it wrote. A status timeline is the platform's primitive for
  several independent statuses of one entity, each with its own expiry
  (banned *and* muted); an issue has exactly one state at a time and none
  expires, which is what the interval ledger states.
- **The usage page** (`GET /api/usage`, the platform's `usage_report` over
  the `marketplace_usage` meter) counts a request once, when its usage
  becomes final — at the report before the deadline or at the finalize job —
  as a `MeterEngine` event keyed `{request}:final` on the member who sent it,
  so a re-rated request is never counted twice. Where that event landed (the
  member, or the organization when the member had left — not re-derivable
  once a membership ends) and its counts are the request's first
  `MeteredUsage` row. An accepted issue that re-rates the request to other
  counts corrects that event in the same transaction
  (`MeterEngine.correct`, a signed correction keyed `{issue}:meter`) by the
  difference between the adjustment and what was metered — the usage page
  goes down (or up) on the member's line and the organization's rollup,
  exactly once; the money follows through the rater.

### Step 6 — batch jobs, a settlement envelope

```
listing (globex serves mistral-large)
  ├── offer: realtime × standard × any   card 3.00 / 15.00 per M
  └── offer: batch    × standard × any   card 1.50 /  7.50 per M   ← its own card
key ──POST /api/v1/batches──▶ JOB (one offer for every item, due_by = now + 24 h)
        │  one transaction: contract, batch-pool places, job, per item a
        │  request + SNAPSHOT (as accept freezes one) + job item
router ──trailer──▶ item completed, rated on the batch card (like any request)
expiry (finalize tick) ──at due_by──▶ still pending: EXPIRED, no line, hold released
job state = f(items): in_progress | completed | completed_partial | failed
```

- **A second offer, not a flag.** "Batch 50 % off" is globex's mistral
  listing offered again in the `batch` fulfillment mode (latency class
  `async`, `default_sla` 24 h) with a card of its own (1.50 / 7.50 per
  million; provider list 1.35 / 6.75). Nothing anywhere knows it is cheaper:
  a quote in each mode prices its own card (1M/1M tokens: 9.00 batch, 18.00
  realtime), and the rater prices a batch item exactly as any request, on
  the card its snapshot froze.
- **Submission** (`POST /api/v1/batches`, the buyer's key and permission):
  one read of the market at one instant (`market.market_view`), every item
  quoted against it by the one matcher, and the ONE offer every item would
  be sold under chosen — the cheapest in total; items no one offer serves
  are a 409 (submit them as separate jobs). An item declares its tokens and,
  as an accept does, any input `quantities` (`images_in`, `characters_in` …),
  checked by the same rule (`policy.check_quantities_in`, the catalog read
  once for the job), quoted when the card sells them and frozen as declared
  (the job's items answer `declared` beside `quoted`). Each item is a request with its
  own snapshot, frozen exactly as accept freezes one (`traffic.frozen_snapshot`
  is shared), in one transaction with the job and its items. The window is
  the job's: `due_by` = submission + the mode's `default_sla`; each item's
  report deadline runs from `due_by` (it may run at any instant of its
  window). Refused: a mode that is not a batch mode 400, a duplicate
  `custom_id` 400, an item nothing sells 403/409 as an accept is, the batch
  pool full 429.
- **Completion** is the same usage path as any request — the router's
  trailer, or the provider's own report — and it moves the item's request to
  `succeeded` under the request's lock.
- **Expiry — fixture 4** (`batch.expire_due_items`, on the finalize tick,
  before it): every item still pending at its `due_by` is decided in its own
  transaction under its request's lock: no usage, so no ledger line — billed
  nothing — and an estimate's hold is released. A job with one item
  completed and one expired reads `completed_partial` and bills only the
  completed one. The router's usage for an item past its window is refused
  409 (`BatchItemExpired`), before the job has run as after; a provider's
  report of an expired item opens a late-report issue for the operator
  instead of billing.
- **A state that cannot drift.** The job has no state column:
  `batch.job_state` derives it from its items' request states on every
  read (`in_progress` while any is pending, `completed`, `completed_partial`,
  `failed` when none completed). A request's `state` is a column-scoped
  write authority (`traffic.complete_request`, `batch.expire_due_items`),
  moved only under the request's lock, so completion and expiry decide an
  item once: the e2e races the router's trailer against the expiry at the
  deadline with both transactions in flight, round after round, and each
  ends with exactly one of them.
- **Jobs are their organization's.** `GET /api/v1/batches` lists the acting
  organization's jobs; another organization's job — a customer's or the
  provider's it was sold on — is a 404, the answer for one that does not
  exist.
- **The completion callback** is the platform's webhooks
  (`hyperdjango.webhooks`), see "Batch completion webhooks" below; a caller
  without an endpoint polls the job.

### Quota pools

A quota pool is a fulfillment mode's: `priority` draws from `realtime`
(`FulfillmentMode.shares_quota_with`), `batch` and `reserved` are pools of
their own — so a customer whose batch queue is full still sends realtime
traffic, and the other way round.

### Step 7 — quota plans, scoped grants, reserved concurrency

A **quota plan** (`QuotaPlan`, append-only, `POST /api/quota-plans`) is a
named set of limits: `max_in_flight`, `requests_per_minute`,
`tokens_per_minute` (declared input plus `max_tokens_out`, frozen on the
snapshot as `quota_tokens`) and `requests_per_day`. A **grant**
(`QuotaGrant`, a frozen interval ledger keyed by its scope, the operator's
`POST /api/quotas` under `quota.grant`) puts one plan in force for an
organization's use of one pool, narrowed to one of its keys (the platform's
`OrgAPIKey` — the sub-key), a listing or an offer. A new plan for a scope
replaces the grant from an instant; no grant is no limit. The operator ends a
grant now with `POST /api/quotas/{id}/end` (the reason is kept on the ledger
with who ended it): its limits are taken away, so "this organization may buy
nothing" is a plan of zeros put in force, not an ended grant.

Accept and batch submission are admitted in their own transaction
(`quotas.admit`): every grant in force whose scope covers the sale (and, in a
reserved mode, the sale's reservation), each limit read from the rows — in
flight is the scope's pending requests (`InferenceRequest.key_id /
listing_id / offer_id`, fixed at accept beside `pool_mode_id`), a per-minute
rate is the scope's snapshots accepted inside the minute, and a per-day count
is the grant's `QuotaMinute` rows (at most 1,440, written by the admissions
themselves) plus the one partial minute read from the snapshots, so the day
costs the same at a million sales a day as at ten — walked leaf to root.
**Locks** (`locks.locked_key`): every admission takes the organization's
pool lock SHARED, and only a grant being made takes it exclusively (it
backfills the new grant's day count from the snapshots under it); a sale
some bucket covers then takes the pool's counting lock, exclusively, so two
covered sales never both see room for the last place — a sale no grant
covers never waits for another. The order is always shared, then counting;
never an upgrade from shared to exclusive, which two transactions deadlock
on. The first full bucket refuses
429 and names itself: `errors.quota = ["key.realtime.max_in_flight"]` while
the organization still has budget (fixture 7), `org.listing.realtime.requests_per_minute`,
`org.offer.realtime.tokens_per_minute`, `key.batch.requests_per_day`,
`reservation.reserved.max_in_flight`. The refusal carries the IETF
`RateLimit-Policy` / `RateLimit` pair for that bucket (the platform's codec,
`hyperdjango.ratelimit_client`) and `Retry-After`. `GET /api/quotas` shows
every grant with each limit's allowed / used / remaining. The platform's
rate limiter is not used for this: a sale is admitted or refused in the same
transaction that writes it, against every scope at once, and a refusal
spends nothing — its counters are incremented before the decision.

**Reserved concurrency is inventory.** A provider declares how many requests
a deployment serves at once (`POST /api/provider/deployments/{id}/capacity`;
it only grows) and that many `CapacitySeat` rows exist. A customer reserves
seats on an offer in the `reserved` mode (`POST /api/v1/reservations`,
`requires_reservation` on the mode) for whole hours: under the deployment's
lock, free seats are held as `ReservedSeat` intervals — an interval ledger
keyed by the seat, so the database's exclusion constraint holds each seat to
one reservation at an instant and reservations can never hold more seats than
the deployment declared, whoever writes. The reservation is priced on the
offer's card (a `seat_hours` price row on the `marketplace_capacity` meter —
a line of its own, never a token surcharge) and billed at purchase:
`ReservationEntry` lines split three ways by the contract in force, the same
rounding as a request's (`rating.rate_reservation`), balanced
(`balanced_by`). **Prepaid:** every seat-hour of the term is billed once, in
the settlement period open at purchase — a term that runs into later periods
is not accrued across them (the seats are the customer's for the whole term
from that moment), and those periods state nothing for it. The reservation's seats are its organization's in-flight
limit on the offer, and a reserved-mode request with no reservation is 403.
Health samples are not read: the inventory is what was declared and sold.
**Cancelled early** (`POST /api/v1/reservations/{uid}/cancel`, the buyer's
key and permission; the portal's quotas page offers it): under the
deployment's capacity lock the seats go back to the inventory from now, the
reservation ends now, and the unused share of its term — exact, the
platform's accrual `Window.progress` over the term — is given back: every
line of the bill reversed at that share on the opposite side
(`ReservationEntry.reverses_id`, `rating.reverse_reservation`), each
quantized once and the residue taken on the largest line of the short side
(`rating.prorated_reversal`), so the reversal balances to the digit like the
bill, in the period open at the cancel. What ran is kept.

**A request answered in the call that never reports** fails at its answer
deadline (`InferenceRequest.timeout_at` = accept + the mode's `default_sla`,
10 minutes in the seed): the timeout job on the finalize tick
(`traffic.fail_timed_out`) moves it to `failed` / `error_code = "timeout"`
under the request's lock (the same single writer as completion and expiry),
releases its hold, bills nothing, and it no longer holds a place in flight.
The router's usage after the deadline is refused 409; a provider's report of
it opens an issue.

### Step 8 — funded discounts: who pays for a lower price

A discount lowers what the CUSTOMER pays below the list amount its frozen
card prices, and someone funds it; the ledger says who
(`services/marketplace/promotions.py`, `rating._split`). Per priced
dimension, with `L` the list amount:

```
debit  customer_receivable   c = L − Σ discounts
debit  promo_expense          each platform-funded discount   (the platform's book)
debit  provider_payable       each provider-funded discount   (it is owed less)
credit provider_payable       L − take          (spread: its own price p)
credit platform_revenue       take              (spread: L − p)
       take = take_bps × (L or c, the contract's take_base)
debits c + Σd = L = credits (L − take) + take — balanced whatever the discounts
```

- **Ranked by what the customer pays.** A quote line answers `cost` (the
  list) and `net` — the list less the discounts the sale would carry at that
  instant (its contract's funded terms, the promotions in scope), computed
  per metric by the rater's own stacking rule
  (`services/marketplace/ranking.py`: `discount_book` reads the terms and
  promotions for every line at once, `ranked` is pure). The quote, accept
  and a batch's choice of its one offer order by `net`, so a promoted offer
  wins where the customer pays less, not where the list is lower.
- **Promotions** (`Modifier`, `mkt_modifiers`, a frozen interval ledger
  keyed by `(owner, code)`): a percent (`percent_bps` of the list amount —
  of every metric the card sells, or of the one `dimension` it names) or a
  fixed `amount` per `per` units of one dimension, scoped to an offer, a
  listing and/or a customer organization (at least one), optionally under a
  predicate (the one matcher, at rating — an output-phase one included).
  The operator publishes platform-funded ones (`POST /api/promotions`,
  platform permission `promotion.fund`); a provider publishes its own on its
  own offers and listings (`POST /api/provider/promotions`, `publisher`) —
  never on another's (the 404 of an offer or listing that does not exist),
  never scoped to a customer alone (400). A
  promotion starts now or later and is ended, never edited
  (`…/{code}/end`).
- **Riders fund discounts too.** A contract (any scope; a customer rider is
  the customer-specific term) carries `provider_funding_bps` /
  `platform_funding_bps` (together at most 10000) and `take_base` (`list` or
  `discounted`, the default) — `POST /api/contracts`.
- **Frozen at accept.** The promotions in scope at the accept instant are
  written on the snapshot (`modifier_ids`) beside the contract: a promotion
  published after accept never reaches the request, one ended before its
  usage arrives still applies, and a re-rating reverses and rewrites the
  discount lines with the rest. A batch's items freeze the same set.
- **The stacking rule** (`promotions.discounts_for`, pure): the contract's
  funded shares first (provider, then platform), then the promotions that
  apply — every stackable one, highest priority first then the lower id; or,
  when any applying one is `exclusive`, only the best-ranked exclusive one
  (exclusivity is among promotions; it never removes the contract's terms).
  Each is computed on the LIST amount (discounts add, never compound),
  quantized once, and taken in order up to what is left of the list amount:
  the customer pays at least zero and is never credited.
- **Fixture 6** (platform-funded −20 % vs provider-funded −20 %, the worked
  example, take 550 bps): the customer pays **0.0576** either way; the
  platform's promotion posts **0.0144** to `promo_expense` and globex is owed
  **0.068832** (take on the discounted amount) or **0.06804** (take on
  list — the doc's "provider still owed"); globex's own promotion leaves it
  owed **0.054432** (discounted) or **0.05364** (list).
- **Negative spreads.** Under spread pricing a customer paying less than the
  provider is owed is expressible only as a funded discount — the "free when
  filtered" completion as a platform-funded 100 % promotion under the
  `content-filter` predicate balances (provider paid its own price,
  `promo_expense` absorbing the difference). The same zero stated as a
  customer-only card override is still refused at publish, sign and accept.
- **Not discounted:** a quote and an estimate's hold price the list (the
  hold is the upper bound); a reservation's bill takes its contract's funded
  terms and take base but no promotion.

### Batch completion webhooks

The transaction that settles a batch job's last pending item — a trailer or
a provider report completing it (`traffic.complete_request`), or the expiry
job expiring it — announces the job to its organization's webhook endpoints
through the platform's outbox (`hyperdjango.webhooks.emit(..., db=)`), so
the event goes out exactly when the settlement commits
(`services/marketplace/notifications.py`). One event per job, by outcome:
`batch.completed`, `batch.completed_partial` or `batch.failed`, event id
`{job}.settled` (the outbox's idempotency key), the body naming the job, its
state and item counts. Two items settling one job at once serialize on the
job row (`FOR UPDATE`, after the request's lock), so exactly one of them
sees the job done and announces; the e2e races them with both in flight.

Endpoints are the organization's own (owner `EntityRef("org", id)`), managed
through the platform's verbs on the marketplace's routes by a member with
`organization.change` (owner, admin): `GET/POST /api/webhooks`,
`POST /api/webhooks/{id}/rotate`, `…/active`, `DELETE /api/webhooks/{id}`,
`GET /api/webhooks/{id}/deliveries`,
`POST /api/webhooks/deliveries/{id}/redeliver`. Deliveries are attempts on
the service's own job queue (`marketplace.webhooks`), signed
(`Hyper-Signature`, verify with `WebhookVerifier`), retried with backoff and
dead-lettered by the platform; a receiver deduplicates on the event id.

### An estimate is never billable

The router's estimate is taken like any report, but the rater only prices the
customer's side of it and opens a `UsageHold` (an interval keyed by the
request): no rating, no ledger line. The first billable rating (the stream
trailer) closes the hold (`reason = "rated"`). The ledger carries billable
facts only; the open holds of an organization are what a credit or quota
reservation will read. A request no longer in flight (cancelled, timed out,
expired) opens no hold, even when its estimate's rating task runs after it
finished.

### A router-reported cancel

`POST /api/v1/requests/{uid}/cancel` (the router's, `usage.ingest`) moves a
request in flight to `cancelled` under its lock (`traffic.cancel_request`,
one of the state column's writers): finished now, its place in flight in
every quota freed, its estimate's hold released (`reason = "cancelled"`).
It is billed only what its usage measured: the trailer for the part that
ran is still taken and rated (the state stays `cancelled`), a NEW estimate
is refused 409 (a replay of one taken before still answers), and with no
usage nothing is billed. The cancelled attempt's timing may ride along
(`attempt`, outcome `cancelled` / `client_cancel`, validated first, buffered
once the cancel commits). A replay answers `duplicate: true`; a request that
ended otherwise, or a batch item, is 409; `requests_cancelled_total` counts
them.

`POST /api/v1/requests/{uid}/fail` (the router's, `usage.ingest`) is the
failure's verb, for a request in flight with nothing to fall back to (its
stream broke after the first byte, or every candidate after it refused):
`failed` under its lock (`traffic.fail_request`), `error_code` the body's
`error_class` (400 for `none` or `client_cancel`, which are the trailer's
and the cancel's), its place freed and its hold released, billed only what
its usage measured. The failed attempt's timing may ride along (its error
class the failure's). Replays, 409s and 404s as for the cancel. The
platform's own gateway fails a request the same way when its trailer is
refused mid-stream (`usage_refused`), and closes an upstream whose stream
the server never started, reporting the cancel.

### Declared chooses, measured prices

A request's declared input (`tokens_in`, its attributes) chooses the offer at
accept, and the offer is never changed after (changing it mid-flight loses
the audit). The rater prices the MEASURED usage: every price the frozen card
chooses by input size — an input-phase override such as a long-context
surcharge — is chosen again from the measured `tokens_in`. When the
measurement falls outside the band the frozen offer's predicate was chosen
for, the rating stands and a `declaration_mismatch` issue tells the operator
(accepting it records the finding; nothing is re-rated).

### Settlement at scale

- **One request is one unit.** The finalize job settles each due request in
  its own transaction; one it cannot settle is rolled back, counted
  (`finalize_total{result=failed}`), logged, and tried on the next run — it
  never stops the requests behind it. It reads batches keyset-paged by
  `(report_due_at, id)` until one comes back short or its 45-second budget
  (inside the one-minute tick) is spent.
- **A member who left.** Their metering account is deactivated (the
  organization layer's rule: what was spent stays, the account records no
  more), so the usage they sent while a member is counted on the
  organization's account. With the organization's account deactivated too,
  the request still settles and the skip is counted
  (`usage_metered_total{account=unmetered}`).
- **Settlement is not selling.** A paused or suspended provider cannot
  publish, but still reports usage for requests it sold and reads its
  payable. A generation id already reported for another request is a 409,
  never a duplicate. A report's `occurred_at` must fall between the request's
  accept and now (+5 minutes of clock skew).
- **The provider's organization** is frozen on the snapshot at accept; every
  payable line of every re-rating names it.

### Currencies

A quote and an accept are made in the buyer's billing `currency` (USD when
not given; one the marketplace does not price in is a 400): only cards
priced in it are candidates, and amounts in two currencies are never
compared. A statement carries each request's currency and `totals` per
currency, never one sum across them.

### Concurrency

Every transaction that rebuilds a listing's routing rows (publish, close, a
state change) takes the listing's row lock first, so two of them never
re-insert each other's index rows and a state change never undoes a
retirement it raced. The e2e holds that lock from another transaction and
watches the writer wait on it in PostgreSQL's lock graph.

A provider's catalog is capped where it grows: at most 256 listings, 512
deployments, 64 pricing windows and 512 predicates
(`market.MAX_*_PER_PROVIDER`), counted and inserted under the provider's
catalog lock as one decision, a provider past one refused 409 by name. Every
read of a provider's catalog (`GET /api/provider`, its portal pages) returns
all of it, so the caps are what bound those reads; `GET /api/predicates`
lists at most 1,024 (a provider's own and the platform's).

Settlement runs under the request's row lock (router usage ingest, the
rater, a provider report, finalize, a batch item's expiry, an issue
decision). The e2e races three pairs with both transactions in flight — a third
connection holds the request's lock until PostgreSQL shows both writers
waiting, then lets them go — three rounds each: a trailer against a provider
report (the report is the one final usage, one rating prices it), two
acceptances of one issue (one adjustment and one `accepted` state; the other
is refused `IssueClosed`), and the rater against a provider report (the
report is priced once whoever wins, the rating chain stays linear). Every
request balances after each. The batch e2e (`scripts/test_e2e_marketplace_batch.py`)
races a batch item's completion (the trailer) against its expiry at the
deadline the same way: each round ends completed and billed, or expired with
the trailer refused and nothing billed — never both.

### Step 9 — issues, reserves, dual statements

```
any party ──open──▶ ISSUE on a request | batch | statement line (its own sales only)
   open ──counterparty──▶ answered        open ──timer (respond_by)──▶ escalated
   open|answered|escalated ──operator──▶ accepted (re-rate / credit) | rejected
   open|answered|escalated ──opener──▶ withdrawn          each state → both parties' webhooks
every line (rating, reservation bill, settlement posting) ──▶ period_start (lock: shared)
operator ──close YYYY-MM USD (lock: exclusive)──▶ reserve holds + releases (postings)
   ──▶ customer invoices │ provider settlements │ platform book  (same lines, Σ = 0)
   ──▶ append-only statements; a later correction lands in the next period
```

- **Issues** (`services/marketplace/issues.py`): a customer opens
  `usage_dispute` / `quality` on its request, `batch_sla` on its job,
  `statement_error` on a line of its invoice; a provider `usage_dispute` or
  `statement_error` (its late reports open `late_report` by themselves); the
  operator any of them. An organization that is not a party of the subject
  is told it does not exist (404). The states are the interval ledger's,
  and every move has ONE decider (`TRANSITIONS`); a move takes the subject's
  lock (the request row) then the issue's row, reads the state in force and
  is refused by name — 409 once decided, 403 when it is another party's move.
  A party-opened issue has an answer deadline (`respond_by`, 3 days; 5 for a
  statement line); the finalize tick escalates one left open past it. Each
  state is announced to both parties (`issue.<state>`, event id
  `{issue}.{state}`), in the transaction that made it. The operator accepts
  with corrected usage (`metrics` — an adjustment record, re-rated), a
  `credit` funded by the platform or the provider, or both.
- **Settlement periods** (`periods.py`): calendar months in UTC, one book per
  currency. A line's period is decided when it is written — the month it is
  written in, or the first month after the last closed one — under the
  book's key taken SHARED (`locked_key(..., shared=True)`, a platform
  extension this step added); the close takes it EXCLUSIVELY, so no line
  straddles a close. A re-rating or credit written after its period closed
  is posted in a later one and marked `adjustment`.
- **The close** (`settlement.py`, `POST /api/settlement/close`, permission
  `settlement.close`): periods close in order, once, after they end. It
  posts the reserves, then states the period three ways from the SAME lines
  (every line carries its sale's customer and provider and its `role` —
  charge, payable, revenue, discount): each customer's invoice (list per
  metric, discounts by funder, credits), each provider's settlement (payable,
  discounts it funded, reserve held / applied / released, credits; memos for
  list, take and platform funding) and the platform's book (take, promotion
  expense, credits). Before COMMIT it checks each view against its account
  summed straight and that the parties sum to zero (`Unreconciled` rolls
  back). Reservations' seat-hour lines are on both statements. Statements,
  their lines, the period and the postings are append-only at the database.
  The statements are announced to their parties after COMMIT
  (`announce_statements`, idempotent per statement and endpoint), so no
  rater waits on the webhook outbox. Every statement of the close's
  transaction — the wait for the book's key included — runs under
  `MARKETPLACE_CLOSE_STATEMENT_TIMEOUT` seconds (default 120; a
  transaction-local `statement_timeout`): past it the close is cancelled
  (`QueryCanceled`, 503), nothing commits, the writers waiting on the key
  go on, and it is counted (`period_closes_total{result="timed_out"}`) and
  logged. A close whose books do not reconcile is refused `Unreconciled`
  (409, its findings named), counted (`result="unreconciled"`) and logged;
  every later period of the book waits for it.
- **The dispute reserve**: `Contract.reserve_bps` (a term — per provider,
  listing or rider). At a close, that share of what the provider is owed
  under the contract in the period moves from its payable to
  `dispute_reserve`. The period's dispute window ends when the next period
  closes (a later issue or late report on it is 409); the reserve goes back
  at the first close after that with no issue on the period undecided — first
  the part covering the provider's corrections to the period's sales since
  (`reserve_applied`), then the rest (`reserve_release`). A release is a
  posting, never an edit.
- The e2e `scripts/test_e2e_marketplace_settlement.py` runs a month with
  promotions, a reservation, a batch and re-ratings, fixture 3 with reserves
  (the late report's issue, the invoice unchanged until accepted, the
  acceptance an adjustment of the next period, the reserve applying exactly
  its payable correction), immutability, the SLA timer, two decisions of one
  issue raced through the shared harness, and disclosure.

### Step 10 — the portal, on the same tables

Sign in at `/login` (the platform's sign-in pages, `hyperdjango.auth.signin`;
accounts join by invitation, so there is no sign-up page) and the browser
lands on `/portal/`. **A page is the API's document, rendered**: each page
handler calls the JSON route's own handler — its guard runs again for the
same request — or the one service function that route calls, and renders
what comes back. There is no second query path, so a page never shows what
the API would not, and the disclosure rule is the API's: another
organization's request, batch, issue or statement is the 404 of one that does
not exist. **A form is the verb's body**: it posts to a thin handler that
reads the form into the JSON route's body model with the platform reader
(`read_body`) and calls the same handler, then lands back on its page (303)
with the outcome as a flash message — a refusal carries the status and detail
the API would have answered (the platform's one mapping,
`hyperdjango.exceptions.refusal_of`). The CSRF middleware checks every form (the
`_csrf_token` field). Nothing on a screen can express more than the verbs
accept, so nothing it sends is something the rater cannot settle (§10.5).

| Page | Who | Reads | Forms (each the verb it posts to) |
| --- | --- | --- | --- |
| `/portal/` | member | `GET /api/me` | — |
| `/portal/provider` | publisher | `GET /api/provider`, each deployment's capacity, each listing's latest review step | list a model (draft), move a listing's state (only the moves open to it: submit for review, withdraw, pause, resume, retire), add a deployment, declare seats |
| `/portal/operator/reviews` | operator (`listing.review`, no organization) | `GET /api/listings/review` | approve a listing, reject it with a reason |
| `/portal/provider/offers` | publisher | `GET /api/provider` (its offers, on sale / scheduled / ended, with their cards) | publish an offer (one card priced every minute, up to four metric prices each in any unit; windowed sets, overrides, granularity and more metrics stay on `POST /api/provider/offers`), close one, add an access rule, end one (each offer lists its rules in force) |
| `/portal/provider/promotions` | publisher | `GET /api/provider/promotions` | publish a promotion, end one |
| `/portal/provider/usage` | publisher | `GET /api/provider/statement` (payable by request) | — |
| `/portal/provider/contract` | publisher | `GET /api/provider/contracts` (every version reaching its sales, scheduled ones marked; what each listing sells under now) | — (contracts are the operator's) |
| `/portal/quote` | member | `POST /api/quote`; htmx asks for the lines alone (`Vary: HX-Request`) | the quote itself |
| `/portal/requests`, `/portal/requests/{uid}` | member | `GET /api/v1/requests`, `GET /api/v1/requests/{uid}` | — |
| `/portal/batches`, `/portal/batches/{uid}` | member | `GET /api/v1/batches[/{uid}]` | — |
| `/portal/account` | member | `GET /api/statement` (receivable by request, totals per currency) | — |
| `/portal/quotas` | member | `GET /api/quotas`, `GET /api/v1/reservations` | cancel a reservation (buyer) |
| `/portal/issues`, `/portal/issues/{uid}` | member | the issues about its sales | open one (buyer, reporter); answer as the counterparty, withdraw as the opener |
| `/portal/statements`, `/portal/statements/{uid}` | member | `GET /api/statements[/{uid}]`, grouped per period and currency | — |
| `/portal/webhooks` | owner, admin | `GET /api/webhooks` and each endpoint's deliveries | register (the secret shown once), rotate, pause / resume, remove |

**The decider rules decide what is offered.** An issue shows "answer" only to
the counterparty and "withdraw" only to the opener, and only from a state
that move leaves (`issues.moves_for`, the same rule `check_move` enforces —
the verb decides again under the issue's lock). A member without
`issue.open` is shown no moves.

Two read routes were added for the pages and are the API's too:
`GET /api/v1/requests` (the organization's latest requests) and the
provider's offers on `GET /api/provider` (each with its mode, tier,
predicate, cards, who ended it and why). The seed adds one member per role on
its own — `rex` (globex, reporter), `pia` (acme, publisher), `bea` (initech,
buyer) — so every role's view is somebody's.

`scripts/test_e2e_marketplace_portal.py`: every role's pages (and the 403s of
the ones it does not hold), disclosure, a CSRF refusal that writes nothing, a
listing → deployment → capacity → offer → close → promotion round trip
through the forms with the API reading each step, a refused form's flash,
the issue moves by decider, the quote page against `POST /api/quote` and its
htmx partial, webhook endpoints managed through the forms, and — with the
wall clock moved past the month in process and the period closed — the
statements pages' totals equal `GET /api/statements`, per period and
currency, for a customer and a provider.

### The ten fixtures, kept forever

`scripts/test_e2e_marketplace_fixtures.py` holds the architecture's §10.6
fixtures, one named test each, over HTTP (the verbs whose clock must move —
a late report, a batch item's expiry — run in process under the moved wall
clock, and their results are read back over HTTP):

| # | Fixture | What it asserts |
| --- | --- | --- |
| 1 | 16:59 vs 17:01 ET | acme's llama: peak card 2.10, off-peak 1.05 (1M/1M), one offer, two cards, every minute of the week in exactly one window |
| 2 | trailer then report | reasoning card 0.012332 → one reversal bundle of every line → 0.013208; mistral 0.072 → 0.078 = 0.07371 + 0.00429 |
| 3 | report after the deadline | issue opened, report disputed, invoice 0.072 unchanged; the operator accepts → one bundle to 0.075 |
| 4 | batch item expired | job `completed_partial`, the expired item billed 0 with no line, its late usage 409 |
| 5 | `content_filter` output | completion 0 and prompt billed (0.0007) on one card, nothing billed on a card overriding both |
| 6 | platform vs provider −20 % | the customer pays 0.0576 both ways; globex owed 0.068832 / 0.06804 vs 0.054432 / 0.05364 by take base |
| 7 | sub-key 429 | `errors.quota == ["key.realtime.max_in_flight"]` with the organization at 1 of 10 |
| 8 | unknown `widget_tokens` | quarantined (in `/api/unmapped`), the known meters rate to the quote |
| 9 | offer paused after accept | listing paused AND offer closed; the in-flight request rates on its frozen offer, card and contract |
| 10 | unbalanced after a fixture | the trailer is taken (201); the rater holds an `unratable` issue, nothing is rated, the journal stays balanced |

### Analytics capture — client applications and attempt timings

The marketplace has no data plane: a router dispatches each request and
reports back. Two facts are captured for performance analytics, both
telemetry, neither ever read by the rater, the finalize job or settlement.

**Which application sent a request** (`services/marketplace/client_apps.py`, the
verbs; `client_app_attribution.py`, what accept runs).
A customer organization registers its applications — `POST /api/v1/apps`
(`clientapp.manage`, carried by the `buyer` role), a slug, a display name,
an optional https origin, at most 64 per organization, retired ones included
— and may bind any of its keys to one (`POST /api/v1/apps/{slug}/keys`,
`POST /api/v1/apps/unbind`); `rename` changes the display name, never the
slug; `retire` ends the app's bindings and attributes no new request. At
accept the request is attributed, first match wins: the key's binding (a
header naming another app is ignored and counted as a conflict), the
`X-Client-App: <slug>` header, the origin of the `HTTP-Referer` (OpenRouter's
spelling) or `Referer` against a registered origin, else unattributed. A
header naming no registered app is counted, never stored — a header names an
app, it never mints one; every header is hostile (over-long, non-ASCII,
another scheme, credentials, a bad port, a lookalike host attribute nothing,
and never fail the accept). The answer is frozen on the snapshot
(`RequestSnapshot.client_app_id`) and shown to the organization
(`client_app` on the accept and the request view); a provider is never told
its customers' applications. Resolution reads a per-organization table built
once per generation into a pinned `BuildOnceCache` — accept adds no database
round trip; every verb raises the named generation `mkt-client-apps` in its
transaction, this process adopts it at COMMIT, another within five seconds
(`mkt_client_app_resolve`: 826 ns at one thread, 3.72x at 8 — 73 % of the
machine's control). The portal's page is `/portal/apps`.

**How each attempt performed** (`services/marketplace/analytics.py`). The
router's stream trailer may carry the attempt's timing block (`attempt`) —
`queue_us`, `route_us`, `ttfb_us`, `ttft_us`, `ttft_content_us`, `e2e_us`,
`client_e2e_us` in integer microseconds on the router's one monotonic clock,
an outcome and error class, the upstream status, the inter-token gaps as an
exponential histogram — and an attempt that produced no usage (a connect
failure, a 5xx before the first byte, a timeout, a client gone) is reported
on its own, `POST /api/v1/requests/{uid}/attempts` (the router's only, 202).
Each timing is the platform metric of its name (`queue_duration` …
`client_duration`, and `request_duration` — dispatch to the last token,
never the router's own queue), validated by the platform's normaliser; what
the stream's order makes impossible — a route after dispatch, a first byte
after the first token, content before any token, a client answered before
the last token, an outcome its error class contradicts, a trailer's
`request_duration` other than the block's `e2e_us` — is refused 400 by name
before any usage is taken. Each attempt becomes one `AttemptTiming` row
(idempotent by `{uid}:{attempt_no}`, the request's frozen dimensions and
application copied from its snapshot, the report's tokens beside the
timings), through a background-only `BatchWriter`: the report pays an
append, the periodic flush writes, a failed flush re-buffers, 100,000 rows
at most are held (the oldest dropped and counted).

### Analytics surfaces — every audience reads the rollups

The rollup job (`rollups.py`) folds the attempt rows and the ledger lines into
`PerfRollup` cells; every surface reads those cells through one read path
(`analytics_read.py`: a bounded, indexed range read, merged per group,
money per currency, keyset-paged by the group key with a signed cursor,
percentiles always with their count) and never the facts. Output is kept
whole and in its parts: `output_tokens` (every generated token),
`content_output_tokens` and `reasoning_tokens` (summed over the attempts whose
report split it — a report of `tokens_out` alone splits nothing, so the parts
sum to at most the whole) and `reasoning_share` of the split output.

| Surface | Who | What |
|---|---|---|
| `GET /api/v1/analytics/usage`, `/export` (CSV), `/portal/analytics` | a member with `analytics.view` (the `buyer` role, or `analyst` alone) | its own tokens, requests, money and every normalized price, by model / provider / app / key / mode, per currency (not by `streamed`: money is the request's, streaming an attempt's) |
| `GET /api/v1/analytics/performance` | same | its latency and rates beside the market's for the listings it used |
| `GET /api/v1/analytics/requests/{uid}` | same | one of its requests' attempts, as timed |
| `GET /api/public/models`, `/api/public/models/{slug}/providers` | anyone (no cookie, ETag, cached a minute) | public offers' list prices and blended 3:1 price; latency, rates and uptime only where the cells hold `MARKETPLACE_PUBLIC_K` (5) customers and `MARKETPLACE_PUBLIC_MIN_REQUESTS` (100) requests — private offers never |
| `GET /api/provider/analytics`, `/portal/provider/analytics` | a publisher | its own listings; customers counted, never named; its rank per model |
| `GET /api/internal/analytics` | the operator (`analytics.inspect`) | rollup lag and holes, attempts by error class, attribution quality per organization, claimed vs measured time to first token |

Prometheus: `attempt_ttft_seconds` / `attempt_tpot_seconds{mode_class,
streamed}` on the OpenTelemetry GenAI buckets (observed once per attempt by
the job, after its commit — on the process that ran that tick, so sum them
across processes) and `analytics_rollup_cells_total{grain}` beside the
capture's counters. `analytics_lag_seconds{source}` is read by every serving
process from the job's cursors every 15 s (`rollups.install_lag_readings`) and
aged every drain tick, so any process's scrape shows the true lag. `hyper doctor` (category `marketplace`):
`analytics_lag`, `analytics_gaps`, `timing_writer_drops` (the `WriterDrop` rows
every serving process records once a flush succeeds after its buffer dropped
attempt rows — every process's losses over the last day, not one live
counter), `attribution_quality`, `public_k_config`, `rollup_cardinality`. The
money path (rating, settlement, reports, periods, issues) imports none of it
(`tests/test_money_path_does_not_import_analytics.py`).

### What the operator sees

Counters and gauges (`services/marketplace/observability.py`, exported at
`/metrics` when `TELEMETRY_ENABLED` is set — the operator's read: the route
requires the platform permission `telemetry.read`, since the business
counters say how much is sold, refused and disputed across every
organization), every label a code-declared
enum: `hyperdjango_marketplace_accepts_total{result}`, `…_access_refusals_total{reason}`,
`…_ratings_total{result}`, `…_unmapped_codes_total{reason}`,
`…_provider_reports_total{outcome}`, `…_issues_total{kind,decision}`,
`…_usage_metered_total{account}`, `…_finalize_total{result}`,
`…_unpriced_billable_total`, `…_quota_refusals_total{scope,limit}`,
`…_reservations_total{result}`, `…_requests_timed_out_total`,
`…_timeout_failures_total` (requests past their answer deadline the timeout
job could not settle in a run), `…_batch_jobs_total{result}`,
`…_batch_items_total{outcome}` (`completed`, `expired`, and `failed` — an
item the expiry job could not settle this run),
`…_discount_lines_total{funded_by}`, `…_webhook_events_total{state}`,
`…_metric_mappings_total{kind}`, `…_remaps_total{outcome}`,
`…_client_app_attribution_total{source}`, `…_client_app_conflicts_total`,
`…_client_app_unregistered_total`, `…_attempts_total{outcome,error_class}`,
`…_timing_refused_total{reason}`, and the gauges
`…_finalize_backlog`, `…_finalize_oldest_due_seconds`, `…_batch_overdue`,
`…_batch_oldest_overdue_seconds`, `…_rating_backlog` and
`…_rating_oldest_wait_seconds` (the rating queue's lag: billable usage not
yet rated at the last finalize run, and how long the oldest has waited) — the
ages re-aged every drain tick, so a stopped job shows. Issues opened and decided log at info, an unratable
request at error, a request the finalize job could not settle at warning; a
batch submitted, a run that expired items or timed requests out, a plan made,
a grant, a capacity declared, a reservation and a metric mapping at info. A
request's view lists the billable metrics its frozen card does not sell
(`unpriced`) — recorded and rated at nothing, never silent.

The service registers its own doctor checks (`services/marketplace/checks.py`,
`app.doctor_check`), run beside the platform's by
`uv run hyper doctor --app services.marketplace.app:app` (`--category
marketplace` for these alone): `ledger_balance` (FAIL when any request's
or reservation's lines do not balance — only a session with the triggers off
can write one now), `finalize_backlog` (WARN when billable usage has been past its
deadline and still provisional for more than ten minutes: the job is stopped
or behind), `rating_backlog` (WARN when billable usage has waited unrated
more than ten minutes: the rating queue is stopped, open-circuited or
dead-lettering), `open_issues` (WARN when an unratable request waits for the
operator, an issue has been open more than three days, is escalated, or is
still open more than ten minutes past its answer deadline — the SLA timer is
not escalating it — and when an estimate hold is still open on a finished
request with nothing left to decide, held against its customer's credit),
`stuck_batches` (WARN when a batch item has stayed pending more than ten
minutes past its window's end: the expiry job is stopped, and its job never
finishes), `listings_in_review` (names every listing waiting on the operator's
review with how long since it was submitted; WARN once one has waited more
than two days — it sells nothing until it is decided), `quota_pressure` (WARN naming every grant limit at 90 % or more of
what it allows: its organization is about to be refused 429; FAIL when a
grant's day count disagrees with the snapshots it counts — written around
the admission, recounted by making the grant again),
`capacity_inventory` (FAIL when a seat is held twice at an instant, by a
reservation of another deployment, or a reservation holds other than the
seats it bought — the database and the verb make each impossible),
`settlement_reconciliation` (FAIL when one of the 24 most recent closed
periods' lines, recomputed, no longer give the statements its close issued
or its parties do not sum to zero), `settlement_close_due` (FAIL naming the
first period of a book that cannot close — it does not reconcile, with its
findings — and every period queued behind it; WARN when a period ended more
than five days ago unclosed, naming the next to close, an empty month in
between included, since periods close in order) and `remap_backlog` (WARN when a mapped metric
code has waited more than ten minutes to reach a request that carried it:
the mapping's re-rating task is stopped or dead). `ledger_balance` covers the settlement
postings too, and `open_issues` counts escalated issues. The step-9 counters:
`…_period_closes_total{result}` (`closed`, `refused`, `unreconciled`,
`timed_out`), `…_reserve_postings_total{kind}`,
`…_issue_credits_total{funded_by}`, `…_statements_issued_total{view}`. The built-object
caches' overflow is the platform's `perf/buildonce`, read from the serving
process.

### Spot prices that post themselves, and the spot market's numbers

A spot policy's `mode` says who posts its asks. `push` — the provider, through
the API. `schedule` — the platform, from one of the provider's windows (weekly
spans plus dated exceptions) and two price sets, `open` and `closed`: the job
(`marketplace.spot_ticks`, every minute on the claimed scheduler,
`spot_jobs.py`) posts each boundary's tick two minutes ahead (or the increase
notice and a minute, when longer), effective AT the boundary instant — DST and
holidays included (`WeeklyWindow.next_change`); a missing ask is posted at
once, an ask about to expire with no boundary within 24 h is refreshed. The
move between the two sets is checked against the policy's step when it is set,
and so is every weekly stretch against `min_interval` and a minute (the job's
cadence). `formula` — the platform, from the deployment's demand: `u =
requests / (declared_rps × period)` from the analytics' market minute cells
the rollup has finished folding (one read per run, never per request; a
period at least `min_interval` and a minute), `û` its EWMA (kept on the tick, `index_ewma`), `base · (1 + k(û −
target))`, clamped into the floor, ceiling and step at the ledger's scale
(`spot_modes.py`); an index more than two periods behind posts nothing. Every
mode posts through the one verb with idempotency keys made of the policy and
the instant or period, so a doubled or restarted run posts each tick once. A
tick the job decided and the verb refused, or a stale index, is
`spot.tick_refused` to the provider's endpoints (once per tick meant).

A policy change that could sell above the ask in force (replacing the policy,
or ending it onto a dearer card) takes effect only after the increase notice
in force; the step is measured from the last ask whatever policy posted it;
at most one change per offer per `MARKETPLACE_SPOT_POLICY_MIN_INTERVAL`.
An accept, a fallback, a batch submission and a price lock read the chosen
offer's ask from the tables now (`accept.SpotRecheck`,
`spot_ask.fresh_states`); the per-thread board serves quotes and explain.
Spot has one clock, the platform's: every policy span, tick instant and lock
expiry is written at `spot.spot_now` — `utc_now()` read under the offer's
spot lock, never before the offer's latest recorded instant, so app hosts
whose clocks differ post in the lock's order — and judged at a quote's,
an accept's or a lock's `utc_now()`.

Customers subscribe to a model's asks (`spot.price_moved`: below / above a
price per canonical unit, or a move of N basis points; ≤ 50 per organization
and ≤ 1000 per model, once per subscription per tick, only for offers on sale
the organization may be shown). The events are judged after each tick
commits, from the tick table (`spot_notify.announce_ticks`, a watermark fold
on the webhook queue's idle workers and the minute scheduler) — never in the
post's transaction.

The rollup job folds a third source, the route decisions (one per accept and
one per batch item — a refused batch's items each refused on their own reasons
or `batch_refused` with the job), into the `demand` grain (model, mode, tier):
decisions, routed, refused on price, the stated
per-request and per-unit bids (sketches), the unfilled demand (Σ and sketch of
the least each price refusal would have cost); the market grain gains the spot
sales' list amount and quantity per metric, whose ratio is the clearing price.
`SpotTickDaily` keeps each offer's day (open, high, low, close, time-weighted
average, ticks, covered seconds) for 3 years, written after the day ends from
the ticks (kept 90 days). The public page `GET /api/public/models/{slug}/spot`
shows the asks in force of public spot offers, the best ask per metric, the
daily history and — only past k organizations and the decision floor, as
percentiles, rates and bands — the demand side. The operator reads the exact
numbers and the manipulation signals (the provider's own pushed moves only;
bait: sold above its own time-weighted average, or asks withdrawn before a
fill as a habit; collusion: providers moving together minute by minute) at
`GET /api/internal/spot` (withheld by name past the read's bound), and
doctor `marketplace.spot_signals` WARNs naming them; nothing acts on them
automatically — the operator may `suspend_spot` (audited): the policy is
replaced by a suspended copy under which no ask is in force or may be posted
and the offer is not routed at all until the suspension is lifted. Only offers
on sale (an active listing, the offer's span: `market.offers_on_sale`) are
shown on any spot page or named in an event.

### The order book — asks (OB1)

An instrument is `(model, mode, tier, currency)` and a class: RATE (every
offer's customer price per metric, per canonical unit) or CAPACITY (a
reserved mode's seat-hour price and, once per deployment, the seats free for
a whole term from `MARKETPLACE_BOOK_TERM_HOURS`). Instruments are derived from
the offer index by the book job, their tick fixed at creation (1e-12 per
canonical unit; 0.0001 per seat-hour); an ask is shown rounded UP to it, so
`ceil(ask) ≤ bid ⇔ ask ≤ bid`. Every writer that can move an ask raises its
model's `mkt-book-inputs` key as the last statement of its transaction
(`book_inputs.book_inputs_moved`; a gate scans every writer), and the job
(`book.py`, in every serving process, woken by LISTEN with a one-second poll)
RECOMPUTES the touched instruments with the quote path's own readers and diffs
them against their snapshots — an offer closed early, a cancelled reservation,
a paused listing are UPDATEs no watermark sees. Each change is a `BookEvent`
(gapless per instrument, exact values), the book a `BookSnapshot` read through
the `mkt-book` keyed generation into each request thread's own board; asks
that change with no write (a pending increase, a tick's expiry, a card or
predicate window with its dated exceptions, an offer's end, a promotion span,
a reservation's term) are the snapshot's `next_change_at`, stepped at that
instant (`cause = clock`). A step runs at two instants, both on the
snapshot: `at`, the database's clock at the instrument's lock (the step's
order, its events, the input stand-down, halts, suspensions, credit and
bids), and `market_at`, the platform's clock the market inputs are judged at
(`max(utc_now(), the previous market_at)`: offers, rules, cards, promotions,
contracts, reserved seats and spot are written on `utc_now()`);
`next_change_at` and the job's sleep are on the platform's clock. A daily `BookCheckpoint` is where a replay starts;
the operator's verify (`POST /api/operator/book/{id}/verify`, `book.replay`) rebuilds a book from its log. Readers: the public
sees offers with no allow rule at exact prices; an organization what the one
disclosure rule shows it; capacity to non-owners only as a decade band of the
OTHER providers' seats where at least k of them are there. Doctor:
`marketplace.book_fold_lag`, `marketplace.book_snapshot_age`.

### The order book — resting bids (OB2)

A `RestingBid` is a standing request that is never sent (`book_bids.py`):
INDICATIVE only (FIRM is refused by name), on a RATE book a request shape
(`tokens_in`, `max_tokens_out`, attributes, parameters), a `max_price` whose
per-unit caps are on the instrument's grid and a policy body; on a CAPACITY
book seats for the term, `min_fill` and a `seat_hour_limit` on the grid (its
per-request cap derived: seats × term × limit). Terms immutable; an amend is a
cancel and a new bid (`replaces`). Placed by `inference.accept` and folded
exactly as a request (`routing_policy_for`): above a cap in force is 403
`bid_above_ceiling`. The verbs take the instrument's lock and append their own
`bid_opened` / `bid_cancelled` events, so time priority is the opening event's
seq and a cancel is ordered before any later cross. Limits:
`MARKETPLACE_BOOK_OPEN_BIDS_PER_ORG`, `…_PER_INSTRUMENT`, `…_BID_VERBS_PER_MINUTE`
(429), `…_BID_MAX_HOURS`. The job judges bids with the accept's own stages 1–7
(`accept.screen_orders`, batched per organization, key and app — promotions,
contracts, access rules, private and predicate-keyed offers, both caps),
excluding the bidder's own offers and any it may not be shown; CAPACITY also
needs the seat-hour price within the limit and `min_fill` seats free. A cross
(or a better one), an uncross, a suspension (a re-fold after the
organization's routing generation moved refused it — it never crosses until a
later fold resumes it) are `bid_*` events announced to the organization's
webhook endpoints as `book.own_order` state snapshots (event id
`book-order:<bid>:<seq>`). Re-judged: every bid when an ask-side clock
instant, a cold start or the promotions/contracts in force move; otherwise the
new bids, the re-folded organizations' and those the prefilter picks from the
ask changes (`book_depth.rejudged`: per-unit caps exact on the list ask, the
per-request cap against a net floor widened by the organization's discounts).
A key revoked, a membership ended or its roles changed, an organization taken
out of service cancel the bids it no longer stands behind (the platform, by
reason). Others see bids only as banded, cadenced depth
(`KAnonymity.book_band`: price bands fixed per instrument, decade-banded
quantities, k OTHER organizations, the last completed minute); the
organization reads its own exactly (`/api/v1/book/bids`, `/{id}/mine`,
`/portal/bids`). Doctor: `marketplace.book_bid_expiry` (no bid event after a
bid's valid_until), `marketplace.book_bids_suspended`.

## One concern, one authority

| Question                                  | Answered by                                                                                                   |
| ----------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| Who signs in                              | the platform account (`hyper_users`), through `hyperdjango.auth.signin`                                        |
| Who sells, who buys                       | organizations (`install_organizations`); a `Provider` row makes an organization a seller                      |
| Who may publish                           | the `publisher` organization role, carrying `offer.publish`, checked by `Require.org_permission`              |
| Is this offer on sale at that instant     | `IntervalLedgerMixin` — one offer per `(listing, mode, tier, predicate)` at an instant, held by an exclusion constraint |
| Does a rule hold for this sale            | `policy.CompiledPredicate.matches` — the one matcher for offers, access rules and price rows, in two phases    |
| What a metric code is                     | `MetricDefinition` (`mkt_metrics`); an unknown code is an `UnmappedMetric` row, never dropped                  |
| Which card applies at 16:59 ET on Tuesday | `hyperdjango.windows.WindowedChoice` over the provider's `WeeklyWindow`s, by the zone's wall clock            |
| What the declared usage costs             | `hyperdjango.pricing.PriceList` over a `RateCard` of metric-bound entries (`RateCardEntry.for_metric`), one per metric the card sells, each in its unit with its granularity — exact `Decimal` |
| What a quantity is and who may report it  | its platform metric adapter (`hyperdjango.metrics_catalog`): dimension, canonical unit, `measured_by`, the sums it is part of; a report is normalised by `normalise_usage` |
| What a metric code means                  | `MetricDefinition`; a quarantined code the operator mapped is `MetricMapping` (an alias of a catalog metric, or a metric of its own), made once, never changed |
| Which offers can serve a request          | `OfferIndex`, one flattened row per routable offer, rebuilt in the publishing transaction                     |
| Which terms a sale is made under          | `Contract`, an `IntervalLedgerMixin` keyed by scope; resolved once at accept, frozen on the snapshot           |
| Who signs a contract                      | the operator: platform permission `contract.sign` (`Require.permission`), never an organization role         |
| Whether a request's lines balance         | the database: `LedgerEntry.Meta.balanced_by` refuses a COMMIT that leaves a `(request, currency)` group unbalanced (23H04), whoever wrote it; the rater checks its own lines first (`UnbalancedLedger`) |
| Which columns may change after insert     | the database: `Meta.mutable_columns` / `immutable_columns` and `LedgerConfig.frozen` (23H03) — see "Hard rules" |
| Whether a provider is selling             | the operator: platform permission `provider.state`, through `market.set_provider_state` (the column's write authority) |
| Whether an organization may see an offer  | `policy.may_disclose` (through `market.disclosed_to`) — the offer list, one offer, a quote's and an accept's refusals |
| When a request's usage is final           | `RequestSnapshot.report_due_at` (accept + the frozen contract's `report_deadline`); `UsageRecord.finality` moves only in `reports` |
| Who decides a late report                 | the operator: platform permission `issue.resolve`; the issue's states are an interval ledger                  |
| Who makes which move on an issue          | `issues.TRANSITIONS` — one decider per move (counterparty answers, timer escalates, operator accepts / rejects, opener withdraws), under the subject's and the issue's locks |
| Which settlement period a line is in      | `periods.posting_period`, under the book's lock held SHARED by every writer and EXCLUSIVELY by the close (`locked_key(shared=True)`); stored on the line, never recomputed |
| What a party's statement says             | the period close (`settlement.close_period`): GROUP BY over the period's lines by role and party, reconciled to zero before COMMIT; append-only |
| How much of a provider's payable is held  | its contract's `reserve_bps`, posted to `dispute_reserve` at the close, applied / released by postings |
| What the usage page counts                | the platform's `MeterEngine` / `usage_report`, one event per request when its usage is final, corrected (`MeterEngine.correct`) when an accepted issue re-rates it |
| What a batch costs                        | the batch offer's own card (a second offer in the `batch` mode) — never a discount flag                       |
| Where a batch job stands                  | derived from its items' request states on every read (`batch.job_state`) — no state column                |
| Whether a request completed or expired    | `InferenceRequest.state`, a column-scoped write authority (`traffic.complete_request`, `batch.expire_due_items`), under the request's lock |
| How much an organization may use         | `QuotaPlan` (named limits) put in force by a `QuotaGrant` per scope (organization × pool, narrowed to a key, listing or offer); the operator's `quota.grant`; admitted in one decision (`quotas.admit`) |
| How much a deployment can be reserved     | its `CapacitySeat` rows (the provider's declaration, only grows); each held by one `ReservedSeat` at an instant (exclusion constraint) |
| When an unreported request ends           | `InferenceRequest.timeout_at` (accept + the mode's `default_sla`); `traffic.fail_timed_out` fails it under the request's lock |
| What a sale is discounted and who pays    | its contract's funded terms and the `Modifier`s in scope at accept, frozen on the snapshot; `promotions.discounts_for` (the stacking rule); each discount a debit on `promo_expense` or the provider's payable |
| Who funds a promotion                     | the operator (`promotion.fund`) for the platform's; the provider (`publisher`) for its own, on its own listings |
| Telling a customer its batch settled      | the platform's webhooks (`hyperdjango.webhooks`), emitted in the settling transaction; the organization's own endpoints |

## Hard rules held from the start

- **No price outside a rate card attached to an offer.** `RateCardPrice` is the
  only price column; a card belongs to exactly one offer. Cards, prices and
  windows are append-only (`Meta.append_only`): a price change is a new offer
  version from an instant, never an edit of what an earlier instant was quoted.
- **No billable metric as a column on a request.** `mkt_requests` holds state
  and timings only; usage is `mkt_usage_metrics` rows keyed by metric code
  (every known quantity the report stated, canonical) under a
  `mkt_usage_records` row. A new meter is a metric code, never a migration of
  the request table — nor a new platform meter: it is a dimension of the
  usage meter.
- **The snapshot is frozen.** `mkt_request_snapshots` is append-only and
  carries the offer, listing, deployment, provider, mode, tier, the rate card
  and the contract in force at accept. The rater reads both from the snapshot
  — never from the index or today's contracts — so pausing a listing, closing
  an offer or signing a new contract version after accept does not change
  what an in-flight request owes or how it splits.
- **Rated lines are immutable.** `mkt_ledger_entries` and `mkt_ratings` are
  append-only at the database (UPDATE/DELETE raise `restrict_violation`) and
  declare `services.marketplace.rating` their one writer
  (`Meta.write_authority`, so the ORM's set-based writers, the admin and
  `loaddata` refuse them). A re-rating writes a `Rating` naming the one it
  replaces, a reversing line (other side, same amount, `reverses_id`, each
  line reversed at most once) for every line of the replaced rating, then the
  new lines: a request's net is always exactly its latest rating. A CHECK
  holds each line's party shape: the customer or provider organization on
  their accounts, none on the platform's revenue. The balance itself is the
  database's: `Meta.balanced_by = JournalBalance(group=("request_id",
  "currency"))` installs a deferred constraint trigger, so a COMMIT that
  leaves any request's lines unbalanced — from `loaddata`, a repair script,
  raw SQL — is refused with `UnbalancedJournalError` (23H04), naming the
  group. The e2e runs `unbalanced_groups` after the seed and after every
  tour (empty both times) and sends a raw one-sided line (refused at COMMIT).
- **Facts are fixed at insert, from any writer** (23H03,
  `ImmutableColumnError`, a trigger `hyper setup` installs and the ORM's own
  refusal before it). What moves, and why:
  - `mkt_usage_records` — `Meta.mutable_columns = ("finality",)`: the
    settlement clock's one column. `facts`, the source, the instants and the
    request/offer are what the rater re-reads on every re-rating; a rewrite
    would re-price history.
  - `mkt_offers`, `mkt_access_rules`, `mkt_contracts`, `mkt_usage_holds`,
    `mkt_issue_states` — `LedgerConfig.frozen = True`: only the closing
    columns move (`valid_until` only earlier, never before now; `ended_at`,
    `ended_by`, `reason`), and a closed interval is sealed. An offer's cards
    and deployment, a contract's `take_bps` / `report_deadline` / `scope`, a
    hold's amount, an issue state's note are terms. An offer's deployment is
    `RESTRICT` on delete (a frozen row cannot be set to NULL under it).
  - `mkt_providers.org_id`, `mkt_listings.provider_id`/`model_id`,
    `mkt_deployments.listing_id`, `mkt_requests.uid`/`org_id` —
    `Meta.immutable_columns`: who a row belongs to never changes (a provider
    under another organization is a new provider); the rest of those rows
    (state, display names, a deployment's region and URL, a request's
    state and timings) stays the operator's or its verb's.
- **A provider's state has one writer.** `Provider.state` is a
  column-scoped write authority of `market.set_provider_state`, reached by
  the operator's `POST /api/providers/{id}/state` (permission
  `provider.state`); it locks the provider, then each of its listings in id
  order (the lock every rebuild takes), and re-routes them, so a paused
  provider's offers leave the index in the same transaction. The admin shows
  the column read-only; the ORM's generic writers refuse it.
- **Rating is never inside ingest.** Ingest writes the usage record (idempotent
  by its natural key, `{request}:trailer` / `{request}:estimate`, through the
  platform's `insert_new_rows` ON CONFLICT DO NOTHING) and enqueues the rater
  (a `RateRequest` job on the job queue `marketplace.rating`) in the same
  transaction; the rater runs one request at a time (the request row is
  locked) and is idempotent (one rating per usage record). The queue's workers
  run in the service's process (`hyperdjango.jobs.embed.EmbeddedWorkers`, readiness
  checks `marketplace.rating` and its halves `marketplace.rating.workers` /
  `.housekeeping`), and so do the monitor sweeps that recover a job a
  crashed process was running.

### Why the ledger is a service table and not `ChargeRecord`

The platform's `ChargeRecord` (`hyper_charges`) is the ledger of the billing
PERIOD close: its one writer is `hyperdjango.billing` (`Meta.write_authority`),
its lines are keyed by `(account, meter, dimension, period)` with an exclusion
constraint that forbids two PERIOD lines of one dimension overlapping in time,
and an amount carries its sign. A per-request rated line is a different fact:
it belongs to a request, a usage record, a rating and a rate-card price row,
two requests of one customer in the same second are both real, and every
rating is a balanced set of debit/credit entries across customer, provider
and platform accounts. Stretching `ChargeRecord` to hold that would
mean a second writer, a kind excluded from its period rule, and columns it has
no use for. So the marketplace keeps its own ledger table built on the same
discipline — append-only at the database, one declared writer, amounts at
`NUMERIC(38, 18)` through `quantize_for_ledger`, corrections as new lines — and
the invoice that bills a period from it is a later step.
- **An offer's span is the database's.** Publishing takes the interval ledger's
  key lock and refuses an overlap as `IntervalConflictError` (409, unified
  body); a row written around the verb is refused by the exclusion constraint
  (SQLSTATE 23P01).

## Seeded data

| Who                          | Organization     | Role                 | What                                                                                      |
| ---------------------------- | ---------------- | -------------------- | ----------------------------------------------------------------------------------------- |
| `pat`                        | `acme-inference` | owner, `publisher`, `reporter` | provider `acme`: llama 3.1 70B realtime/standard, peak 0.90/1.20, off-peak 0.45/0.60 per M; deepseek-r1 realtime/standard: input 0.55, content 2.19, reasoning 2.19, cached input 0.14 per M (provider list 0.50/2.00/2.00/0.12); kokoro-82m text-to-speech: characters 0.015 per 1K rounded up, audio out 0.006 per minute billed per started second |
| `gil`                        | `globex-gpu`     | owner, `publisher`, `reporter` | provider `globex`: llama offer that ran 60→30 days ago (0.80/1.10), its replacement (0.70/0.95, completion free under `content-filter`), mistral-large (3.00/15.00, provider list 2.70/13.50), mistral-large priority (2.50/12.00) private to umbrella, mistral-large in the `batch` mode — a second offer, its own card 1.50/7.50 (provider list 1.35/6.75); deepseek-r1 in the priority tier: content 2.00 and reasoning 1.00 per M, input 0.50, cached input 0.10; llama-3.1-405b by GPU-second: the router's `request_duration` at 0.0012 per second, started 100 ms, at least 1 s |
| `cara`                       | `initech`        | owner, `buyer`       | customer; its keys may accept requests (`inference.accept`)                               |
| `uma`                        | `umbrella`       | owner, `buyer`       | customer; the one organization globex's private priority offer admits                    |
| `rudy`                       | none             | group `market_router` | the platform router: reports usage (`usage.ingest`)                                      |
| `rex`                        | `globex-gpu`     | `reporter` only      | globex's billing clerk: reports usage with a key, answers issues in the portal           |
| `pia`                        | `acme-inference` | `publisher` only     | acme's catalog manager: the portal's listings, offers, promotions and payable            |
| `bea`                        | `initech`        | `buyer` only         | initech's engineer: keys that accept requests; no webhooks page (not an owner or admin)  |
| the admin (`ensure_admin_user`) | none          | —                    | the operator; edits the catalog in `/admin/`, signs contracts (`contract.sign`), reads the quarantine (`metric.review`), maps a quarantined code (`metric.map`), decides issues (`issue.resolve`), grants quota pool limits (`quota.grant`) |

Contracts: platform default 1500 bps; provider `acme` 1000 bps; provider
`globex` 800 bps; globex's mistral listing 550 bps (the worked example).

Policy: the metric catalog (every quantity a platform metric a card may
price — `requests`, `tokens_in`, `uncached_tokens_in`, `cached_tokens_in`,
`cache_write_tokens_in`,
`content_tokens_out`, `reasoning_tokens`, `tokens_out`, `tokens`,
`characters_in/out`, `audio_in/out_duration`, `request_duration`,
`gpu_time`, `images_in/out`, `web_search`, `tool_calls`; `finish_reason`,
`safety_verdict`, `reasoning_effort`, `tools_enabled` … matchable facts), the
`any` predicate, the platform's output-phase `content-filter`
(`finish_reason = content_filter`), globex's `globex-umbrella-only` allow rule,
and one initech request whose trailer carried `widget_tokens: 42` —
quarantined, its known meters rated.

Passwords come from `seed_password()` — see the seed's log lines.

## Run

```bash
uv run hyper service run marketplace
# or by hand:
uv run hyper setup --app services.marketplace.app:app --drop --seed services.marketplace.seed:run
uv run hyper run --app services.marketplace.app:app --port "$PORT"  # the registry's: `uv run hyper service info marketplace`
```

## Endpoints

One id convention across the API: a document's OWN identifier is `id` (an
offer's row id, a listing's, a request's `req_…` uid, a batch's, a
reservation's, an issue's); a reference to another object is
`<object>_id` (`offer_id` on a request's snapshot or a quote line,
`request_id` on a statement row, a batch item or an unmapped code). The
publish answer, the offer index and `GET /api/offers/{id}` answer an offer
as `id`; accept and `GET /api/v1/requests[/{uid}]` answer a request as `id`.

| Method + path                                  | Who                 | What                                                        |
| ---------------------------------------------- | ------------------- | ----------------------------------------------------------- |
| `POST /api/auth/login`, `/api/auth/logout`     | anyone              | sign in / out                                               |
| `GET /login`, `POST /login`, `POST /logout`    | anyone (browser)    | the platform's sign-in pages; then `/portal/` (step 10, table above) |
| `GET /api/v1/requests`                         | member              | the organization's latest requests, newest first            |
| `GET /api/me`                                  | member              | the acting organization, its roles, provider or not         |
| `GET /api/catalog`                             | member              | models, fulfillment modes, service tiers                    |
| `GET /api/listings?model=`                     | member              | active listings under `results`, `?cursor=` the page's `next_cursor` |
| `GET /api/offers?model=&mode=&tier=&at=`       | member              | the offer index: live offers at an instant, with their cards |
| `GET /api/offers/{id}`                         | member              | one offer, its span and cards (another organization's only while routable) |
| `POST /api/quote`                              | member              | declared tokens and input `quantities` priced against the live offers the routing policy allows in the buyer's `currency` — each line's list `cost` and `net` (after the sale's discounts) — the first 50 in the policy's sort order (no `sort`, the default: by `net`, cheapest first), with `count` |
| `GET /api/provider`                            | publisher           | the acting provider, its listings, deployments, windows     |
| `POST /api/provider/listings`                  | publisher           | list a catalog model (draft)                                |
| `POST /api/provider/listings/{id}/state`      | publisher           | draft ⇄ in_review (submit / withdraw, with a note), active ⇄ paused, → retired (final); never draft → active |
| `GET /api/listings/review`                     | operator            | the listings in review: provider, model, offers, the provider's note |
| `POST /api/listings/{id}/review`               | operator            | approve (on sale, routed) or reject with a reason (back to draft) — `listing.review` |
| `POST /api/provider/listings/{id}/deployments` | publisher           | where a listing runs                                        |
| `POST /api/provider/windows`                   | publisher           | a named weekly window in an IANA zone                       |
| `POST /api/provider/window-days`               | publisher           | dated exceptions on one local date for one or more windows together (closed / open_extra / replace), before the date begins |
| `POST /api/provider/window-days/end`           | publisher           | end them together before the date begins                   |
| `POST /api/provider/offers`                    | publisher           | publish an offer with its cards                             |
| `POST /api/provider/offers/{id}/close`         | publisher           | take an offer off sale from an instant                      |
| `POST /api/provider/offers/{id}/access`        | publisher           | guard an offer with an access rule (allow / deny on a predicate) |
| `POST /api/provider/offers/{id}/access/{rule}/close` | publisher     | end an access rule from an instant (now); what it decided before stays |
| `POST /api/provider/predicates`                | publisher           | a predicate for the provider's offers, prices and access rules |
| `GET /api/predicates`                          | member              | the predicates the organization may use                     |
| `GET /api/metrics`                             | member              | the metric catalog                                          |
| `GET /api/unmapped`                            | operator (`metric.review`) | the quarantine, newest 500 first: one row per code per usage record still standing (a superseded record's copy is not listed again — an adjustment carries the quarantine of the record it replaces), with what was reported and what each code is now mapped to |
| `POST /api/metrics/map`                        | operator (`metric.map`) | map a quarantined quantity code onto a catalog metric (`metric_code`) or define it (`define`); re-rates its requests on their frozen cards |
| `GET /api/metrics/mappings`                    | operator            | every mapping and what it did to the requests that carried its code |
| `POST /api/orgs/{slug}/keys`                   | member (platform)   | mint an organization API key                                |
| `POST /api/v1/requests`                        | buyer (key/session) | accept: route through the routing policy (organization, app, key and the body's `provider`) to the first candidate its sort ranks that the contract and quotas admit — no `sort`, the default: a draw weighted 1/net² from the request's seed — and freeze it |
| `POST /api/v1/route/explain`                   | buyer (`inference.accept`) | where an accept of this body would be routed and why, nothing admitted; `seed` (16 lowercase hex digits) reproduces a past accept's draw; a bid's exclusion names the cap and the source holding it (`max_price.tokens_out:ceiling:role:buyer`) |
| bid headers on quote / accept / explain / batch | the caller         | `X-Max-Price-Request: 0.05`, `X-Max-Price: tokens_out=4/M_tokens,tokens_in=0.000001`, `X-Max-Price-Enforcement: route\|cap` — strict (a malformed one is 400 by name), one source with the body's `provider.max_price` (each the lower; services.marketplace.bids). An organization/app/key `max_price` made **mandatory** (`"mandatory": ["max_price"]`) and every spend ceiling are **caps**: a request (or narrower scope) may only lower them — above one: 403 `bid_above_ceiling` naming it (`request:org`, `request:ceiling:role:buyer`). A `max_price` NOT mandatory is a **default**: the bid when the request states none, which the request (or a narrower scope) may replace — higher too — up to every cap in force and no further. No `max_tokens_out` + a per-request bid: the accept answers the `max_tokens_out` the bid pays for. `cap`: the charge never passes the bid; the take is a share of what is collected, the excess `bid_cap` lines funded by the provider up to what the sale leaves it owed and by the platform past it (offers whose contract does not `honours_bid_cap` are excluded `cap_not_honoured`). A spend ceiling binds requests in its currency; a principal a ceiling binds in another currency only is refused 403 `bid_above_ceiling: currency:<source>`. A stored organization/app/key `max_price` names its currency (`"currency": "USD"` inside it — 400 `max_price.currency` without one): caps fold per currency, a default in another currency is not the request's bid, a mandatory one in another currency refuses the request the same way (`currency:org`); a request's own `max_price.currency`, if stated, is its billing currency (another is 400) |
| `POST /api/quote` with `lock: true`            | member              | beside every line priced at a spot ask, a `price_lock` (signed; the offer's policy's lock TTL, ≤ 120 s, by the platform's clock); an accept with `price_lock` is priced at the locked tick — 409 `price_lock_invalid` (`malformed`, `foreign`, `expired`, `tick`, `offer`) when it cannot be honoured |
| `POST /api/provider/offers/{id}/spot-policy` with `mode: schedule` / `formula` | publisher | `schedule: {window_id, open, closed}` or `formula: {base, target, k, smoothing, period_seconds, declared_rps}` — the platform posts the asks; the first at once |
| `GET`/`POST /api/v1/spot/subscriptions`, `DELETE …/{id}` | `analytics.view` | price subscriptions (`spot.price_moved`): `{model, metric, threshold: below\|above\|change_bps, value, unit?}`, ≤ 50 |
| `GET /api/public/models/{slug}/spot`           | anyone              | asks in force of public spot offers, best ask, daily history, the demand side under k-anonymity |
| `GET /api/internal/spot?model=&window=`        | operator (`analytics.inspect`) | a model's clearing price, best ask, bids, spread, fill rate, unfilled demand — exact; the manipulation signals |
| `GET /api/public/book`, `/api/public/book/{id}` | anyone              | every instrument; one book's asks (L1/L2) of public offers, capacity banded — cached per second, ETag |
| `GET /api/v1/book`, `/api/v1/book/{id}`         | organization member | one book as the organization may see it                                                 |
| `GET /api/provider/book/{id}`                   | publisher           | one book with the provider's own offers and seats exact                                 |
| `GET /api/internal/book/{id}`                   | operator (`analytics.inspect`) | one book exactly                                                                     |
| `POST /api/operator/offers/{id}/spot/suspend`, `/lift` | operator (`spot.suspend`) | suspend an offer's spot price (audited; the offer is unroutable while suspended), lift it |
| `GET /api/v1/spend-ceilings`                   | `billing.ceilings.set` | the organization's spend ceilings in force (RBAC bid caps)  |
| `PUT`/`DELETE /api/v1/spend-ceilings/roles/{role}`, `/keys/{id}`, `/apps/{slug}` | `billing.ceilings.set` (`billing_admin`) | the most a role's members, a key or an app may bid in a currency (`{"max_price": {…}, "currency": "USD"}`), from now on / end it (`?currency=USD`) |
| `GET /api/v1/requests/{uid}/route`             | member              | a past request's route decision, disclosed as it could be when decided |
| `POST /api/v1/requests/{uid}/fallback`         | router              | the attempt failed: the next candidate of the request's frozen route, as a new linked request; idempotent |
| `GET /api/v1/requests/{uid}`                   | member              | a request's snapshot, usage, holds, ratings, receivable lines and net |
| `POST /api/v1/requests/{uid}/usage`            | router              | an estimate or the stream trailer (with its attempt's timing block); idempotent |
| `POST /api/v1/requests/{uid}/attempts`         | router              | an attempt that produced no usage, timed (202); idempotent by attempt |
| `POST /api/v1/requests/{uid}/cancel`           | router              | the request was cancelled in flight: its place freed, billed only what its usage measured |
| `POST /api/v1/requests/{uid}/fail`             | router              | the request failed in flight with nothing to fall back to: `failed` by its `error_class`, its place freed; idempotent |
| `GET /api/v1/apps`                             | member              | the organization's client applications and the keys bound to each |
| `POST /api/v1/apps`                            | `clientapp.manage`  | register a client application (slug, name, https origin) — 64 at most |
| `POST /api/v1/apps/{slug}/rename`, `/retire`   | `clientapp.manage`  | rename one (its slug never changes), or retire it (bindings end) |
| `POST /api/v1/apps/{slug}/keys`, `/api/v1/apps/unbind` | `clientapp.manage` | bind one of the organization's keys to the app from now, or end its binding |
| `GET /api/statement?cursor=&limit=`            | member              | the organization's receivable lines, a page of requests under `results`, `totals` per currency, `next_cursor` |
| `GET /api/provider/statement?cursor=&limit=`   | publisher           | the provider's payable lines, paged the same way — the same requests' other side |
| `GET /api/provider/contracts`                  | publisher           | read-only: the contract versions reaching its sales (default, its own, its listings', riders on them, scheduled ones) and what each listing sells under now |
| `POST /api/contracts`                          | operator            | sign a contract version for a scope, from now or later (optional `report_deadline_seconds`) |
| `POST /api/providers/{id}/state`              | operator            | pause, suspend or reinstate a provider; every listing of it re-routed in the same transaction |
| `POST /api/provider/reports`                   | reporter (provider key) | the provider's own usage for one of its requests; idempotent by `generation_id` |
| `GET /api/usage`                               | member              | this month's final usage of the organization, total and per member |
| `GET /api/issues`, `POST /api/issues`          | operator            | every issue with its state history; open one on any subject |
| `POST /api/v1/issues`                          | buyer / reporter    | open an issue on the organization's own request, batch or statement line |
| `GET /api/v1/issues`, `GET /api/v1/issues/{uid}` | member            | the issues about the organization's own sales (another's: 404) |
| `POST /api/v1/issues/{uid}/answer`, `…/withdraw` | counterparty / opener | answer an open issue; withdraw one's own              |
| `GET /api/statements`, `GET /api/statements/{uid}` | member          | the organization's invoices / settlements of closed periods, with lines |
| `POST /api/settlement/close`                   | operator            | close a period (`YYYY-MM`, currency): statements issued, reserves moved |
| `GET /api/settlement/periods`                  | operator            | the closed periods, newest first, with their accounts — a list, never a recomputation |
| `GET /api/settlement/periods/{period}/{currency}` | operator         | one closed period and its reconciliation findings, its books recomputed now (404 when not closed, 400 for a label that is not `YYYY-MM`) |
| `GET /api/settlement/statements/{uid}`         | operator            | any statement, the platform's book included                 |
| `POST /api/issues/{uid}/accept`                | operator            | accept: an adjustment becomes the request's usage; re-rated (also takes `metrics`, a usage dispute's corrected counts, and `credit` + `funded_by`: `platform` or `provider`) |
| `POST /api/issues/{uid}/reject`                | operator            | reject: the disputed report is superseded; the lines stay   |
| `POST /api/v1/batches`                         | buyer (key/session) | submit a batch on the one batch-mode offer serving every item; 201 with the job |
| `GET /api/v1/batches`                          | member              | the organization's latest batches, state derived from items |
| `GET /api/v1/batches/{id}`                     | member              | one batch: state, each item's state, quoted input and bill (another organization's: 404) |
| `GET /api/quotas`                              | member              | the organization's grants (each limit allowed / used / remaining) and pools |
| `POST /api/quotas`                             | operator            | put a plan in force for an organization's pool, narrowed to a key, listing or offer |
| `POST /api/quotas/{id}/end`                    | operator            | end a grant now (its limits are taken away; the ledger keeps it) |
| `GET /api/quota-plans`                         | signed in           | the quota plans                                             |
| `POST /api/quota-plans`                        | operator            | make a named set of limits                                  |
| `POST /api/provider/deployments/{id}/capacity` | publisher           | declare a deployment's seats (only grows)                  |
| `GET /api/provider/deployments/{id}/capacity`  | publisher           | seats declared, reserved and free now                       |
| `POST /api/v1/reservations`                    | buyer (key)         | reserve seats on an offer for a term; billed at purchase    |
| `GET /api/v1/reservations`                     | member              | the organization's reservations and their bills             |
| `POST /api/v1/reservations/{uid}/cancel`       | buyer (key/session) | cancel now: seats back, the unused share of the term reversed, balanced |
| `POST /api/promotions`, `GET /api/promotions`  | operator            | publish / list the platform-funded promotions (`promotion.fund`) |
| `POST /api/promotions/{code}/end`              | operator            | end a platform promotion now                                |
| `POST /api/provider/promotions`, `GET …`       | publisher           | publish / list the provider's own promotions, on its own offers and listings |
| `POST /api/provider/promotions/{code}/end`     | publisher           | end one of them now                                         |
| `GET /api/webhooks`, `POST /api/webhooks`      | org owner / admin   | the organization's endpoints and the event types; register one (its secret shown once, `Cache-Control: no-store`) |
| `POST /api/webhooks/{id}/rotate`, `…/active`, `DELETE /api/webhooks/{id}` | org owner / admin | rotate its secret (shown once, `no-store`), pause or resume it, remove it |
| `GET /api/webhooks/{id}/deliveries`, `POST /api/webhooks/deliveries/{id}/redeliver` | org owner / admin | an endpoint's deliveries; send a finished one again |

`GET /api/offers` and `GET /api/offers/{id}` show only the offers the acting
organization may know of (one disclosure rule, above).

A request, end to end (`$BASE` is the URL `uv run hyper service run marketplace`
prints):

```bash
KEY=$(curl -sb cookies -X POST $BASE/api/orgs/initech/keys \
  -H 'content-type: application/json' -d '{"name": "ci"}' | jq -r .key)
curl -X POST $BASE/api/v1/requests -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' \
  -d '{"model": "meta-llama/llama-3.1-70b", "tokens_in": 1000, "max_tokens_out": 500}'
# → 201 {"id": "req_…", "provider": …, "rate_card": {…}, "quoted": {…}}
# the router (signed in as rudy):
curl -b router-cookies -X POST $BASE/api/v1/requests/req_…/usage \
  -H 'content-type: application/json' \
  -d '{"source": "stream_trailer", "metrics": {"tokens_in": 1234, "tokens_out": 567},
       "facts": {"finish_reason": "stop"}}'
curl -H "Authorization: Bearer $KEY" $BASE/api/v1/requests/req_…
# → ledger lines on the customer receivable, net = the quote for 1234/567 at priced_at
```

Refusals: an unknown key 401; a key whose member holds no `inference.accept`
403; every matching offer the customer may know of refused by its access
rules 403 with `errors.access` = the reason codes; no allowed offer on sale
in the buyer's currency (including only offers the customer may not know of)
409; a sale its terms could not rate (spread pricing over a card that cannot
balance) 409; a usage replay with different counts 409; a malformed report
(a code too long, a quantity past `QUANTITY_MAX`) or an `occurred_at` outside
the request's life 400; a provider report for another provider's request
404 (the answer for a request that does not exist), from a key without
`usage.report` 403, naming a metric the router measures 400, stating a sum
without the parts the request's card prices 400, with a
generation id already taken for different numbers — or for another request —
409; an issue decided twice 409, an unratable issue accepted 409; an id past
what its table can hold 400 in a body, 404 in a path (all with the unified
error body). An unknown code, a wrong-kind code or an input fact in a report
is not a refusal: it is quarantined with its reason and the report is taken.

A card of per-metric prices, each in its own unit (a publisher's session):

```bash
curl -b cookies -X POST $BASE/api/provider/offers -H 'content-type: application/json' \
  -d '{"listing_id": 7, "mode": "realtime", "tier": "standard", "cards": [{"name": "voice",
       "prices": [
         {"metric": "characters_in", "amount": "0.015", "unit": "K_characters",
          "granularity": {"increment": "1", "unit": "K_characters"}},
         {"metric": "audio_out_duration", "amount": "0.006", "unit": "min",
          "granularity": {"increment": "1", "unit": "s"}}]}]}'
# a reasoning card prices {"metric": "content_tokens_out", …} and
# {"metric": "reasoning_tokens", …} — never "tokens_out" beside them (400)
```

The router's trailer, a duration in the unit it names:

```bash
curl -b cookies -X POST $BASE/api/v1/requests/req_…/usage -H 'content-type: application/json' \
  -d '{"source": "stream_trailer", "metrics": {"characters_in": 1001, "audio_out_duration": 2500},
       "units": {"audio_out_duration": "ms"}, "facts": {"finish_reason": "stop"}}'
# 2K characters (0.03) + 3 started seconds of audio (0.0003)
```

A provider report (the provider's billing system, with a key minted by a
member holding `reporter`):

```bash
curl -X POST $BASE/api/provider/reports -H "Authorization: Bearer $GLOBEX_KEY" \
  -H 'content-type: application/json' \
  -d '{"request_id": "req_…", "generation_id": "gen-7731",
       "metrics": {"tokens_in": 10000, "tokens_out": 3200, "reasoning_tokens": 2400}}'
# before the deadline → 201 {"outcome": "superseded", "finality": "final", …}
# after it           → 201 {"outcome": "issue_opened", "issue_id": "iss_…", …}
```

A quote at 16:59 and 17:01 New York time on a weekday:

```bash
curl -b cookies -X POST $BASE/api/quote -H 'content-type: application/json' \
  -d '{"model": "meta-llama/llama-3.1-70b", "at": "2026-10-06T16:59:00-04:00",
       "tokens_in": 1000000, "tokens_out": 1000000}'
# acme: card "peak", cost 2.10   globex: card "standard", cost 1.65
# at 17:01 → acme: card "off-peak", cost 1.05 (now first)
```

## Deferred to later steps

- **Provider onboarding** (`pending` → `active`): providers are made active
  by the operator. (Listing review is built: a provider submits its draft,
  the operator approves or rejects it with a reason, `ListingReview` keeps
  every step.)
- **Synthetic probes** — a provider with no customer traffic has no numbers
  until the gateway sends probe traffic (PA1-10). (Route decisions are in
  the operator's refusals: `refusals.route_decisions`, by outcome.)
- **Rates per second and bursts** — a plan's windows are a minute and a day;
  a per-second rate with a burst is a token bucket, which needs a projection
  the admission can read without scanning (the architecture's "hot cache is a
  projection" — grants stay the source of truth).
- **Workspaces** — the platform's organization key is the sub-key; there is
  no workspace entity between a key and its organization, so grants narrow to
  a key or cover the organization.
- **Health samples** (`deployment_samples`) — the router's choice between
  deployments reads them; reserved capacity is what a provider declared and
  sold, so the inventory never moves with a sampled load.
- **Commit drawdowns and customer-commit funding** (the architecture's
  `commit_drawdown` modifier kind, `funded_by = customer_commit`): a
  prepaid commitment the customer draws down is a balance the ledger does
  not hold yet.
- **Internal processing** (the card's `platform` party, e.g. the router's
  own queue time billed to the buyer): pricing a metric the platform keeps
  as its own revenue needs a `platform` party on the card and a
  platform-revenue line from the rater, which no fixture reads. `PriceParty`
  is customer / provider today. (The router's measured `request_duration` is
  NOT internal: a provider sells it like any metric, and the router is who
  may report it.)
- **The offer index's region / feature / context filters** — the snapshot has
  the columns to carry them (`declared`); the router filters arrive with the
  predicates that match on them.
- **Mapping a quarantined FACT** — the mapping verb maps quantity codes. A
  fact decides which price rows a settled request selected and has an
  assertor rule per reporter (a provider may not assert the router's
  `finish_reason`), so an alias of a fact is its own design; a quarantined
  fact is answered to its reporter.
- **Operator-written platform predicates** — the seed writes the platform's;
  there is no operator endpoint for them (the portal offers only the verbs
  that exist, so it is not on it). The
  metric catalog is extended by the operator in the seed / database today
  (admin is read-only on it).
- **Portal screens with no verb yet** (§9.1): provider-defined quota plans,
  health samples, payouts —
  each waits for its row; a screen without one is not shipped.
- **Funds / credit limits** — quota plans bound requests and tokens, not
  money: a spending limit (a balance an accept reserves against, the open
  holds included) is not built.
- **Payouts and payment terms** — a provider settlement says what the
  platform owes for a period; cash moving (a payout batch pointing at Stripe
  or a wire) and a contract's payment term are not built. The portal
  (step 10) puts the issues and statements on screens.
- **Settlement in a provider's own zone** — the books close by UTC month for
  every party (`Provider.timezone` is still unread): one set of lines per
  period is what makes the dual statements reconcile.

## Tests

`uv run hyper-test marketplace` runs every file below (the pattern matches
each name).

End to end — a fresh database (`hyper setup --drop --seed`) and a native
server each:

| File | What it holds |
| --- | --- |
| `scripts/test_e2e_marketplace.py` | the catalog, offers, accept, usage, rating and the ledger, steps 1–8; the service's doctor checks |
| `scripts/test_e2e_marketplace_analytics.py` | client applications, attribution at accept, attempt timings, a failed flush, drops recorded |
| `scripts/test_e2e_marketplace_analytics_views.py` | the analytics surfaces for customer, provider, operator and the public; the analytics doctor checks |
| `scripts/test_e2e_marketplace_batch.py` | batch jobs, their settlement envelope and completion |
| `scripts/test_e2e_marketplace_fixtures.py` | the ten fixtures of the architecture, kept forever |
| `scripts/test_e2e_marketplace_metrics.py` | rate cards pricing catalog metrics; a quarantined code mapped |
| `scripts/test_e2e_marketplace_operations.py` | router cancel, ranking by net price, dated window exceptions, reservation cancel |
| `scripts/test_e2e_marketplace_portal.py` | every role's portal pages and forms, the listing review |
| `scripts/test_e2e_marketplace_promos.py` | funded discounts |
| `scripts/test_e2e_marketplace_quotas.py` | quota plans, scoped grants, reserved concurrency |
| `scripts/test_e2e_marketplace_rollups.py` | the rollup job: attempt facts and ledger lines folded, watermarks, a late commit |
| `scripts/test_e2e_marketplace_settlement.py` | issues, reserves, dual statements, closes |
| `scripts/test_e2e_marketplace_units.py` | prices in any unit, every metric an ordinary price |
| `scripts/test_e2e_marketplace_webhooks.py` | batch completion callbacks through the platform's webhooks |

Against a seeded database, in process (no server):

| File | What it holds |
| --- | --- |
| `scripts/test_marketplace_cards_per_database.py` | built cards, windows and predicates per database |
| `scripts/test_marketplace_reservation_close.py` | a period close holding a cancelled reservation's reversal |
| `scripts/test_marketplace_window_day_rating.py` | a windowed override rated on an exception date |

Units — no database:

| File | What it holds |
| --- | --- |
| `scripts/test_marketplace_analytics_checks_unit.py` | the analytics doctor verdicts and GenAI histograms |
| `scripts/test_marketplace_analytics_public_unit.py` | the public leaderboard's k-anonymity |
| `scripts/test_marketplace_analytics_read_unit.py` | the analytics readers: what may be asked, how rows group |
| `scripts/test_marketplace_analytics_unit.py` | client-app resolution, timing-block validation, the attempt fact and row |
| `scripts/test_marketplace_checks_unit.py` | the review-queue doctor verdict |
| `scripts/test_marketplace_modifiers.py` | the rater's split with funded discounts |
| `scripts/test_marketplace_price_metrics_unit.py` | normalized price metrics from exact sums |
| `scripts/test_marketplace_ranking.py` | offers ranked by net price |
| `scripts/test_marketplace_reservation_reversal.py` | the prorated reversal, balanced to the digit |
| `scripts/test_marketplace_rollups_unit.py` | the rollup fold, pure |
| `scripts/test_marketplace_spread.py` | which cards can be rated under spread pricing |

Gate: `tests/test_money_path_does_not_import_analytics.py`.
