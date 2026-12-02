# Pricing -- Rate Cards, Rating, and the Charge Ledger

`hyperdjango.pricing` is the one place a quantity becomes an amount. It turns
metered usage into exact `Decimal` charges against a rate card, supports flat,
graduated and volume pricing with effective date ranges, and stores the result
in a `NUMERIC`-backed ledger.

The module is deliberately unbound. It knows nothing about organizations,
subscriptions, entitlements, tenants or users -- it knows meters, dimensions,
quantities, prices and charges. Anything that needs a number in a currency binds
to this module instead of growing its own price columns and its own
multiplication. The dependency direction is one way: pricing may read the
metering dataclasses, and nothing that owns accounts or entitlements imports
pricing.

```python
from decimal import Decimal
from hyperdjango.pricing import Price, RateCard, RateCardEntry, rate

card = RateCard(
    [
        RateCardEntry(
            "llm", "input_tokens", Price.per_million(Decimal("0.30"), "tokens")
        ),
        RateCardEntry(
            "llm", "output_tokens", Price.per_million(Decimal("1.50"), "tokens")
        ),
    ],
    currency="USD",
)

charges = rate(usage_report, card, currency="USD")
# Charge(dimension="input_tokens", quantity=Decimal("1234567"),
#        amount=Decimal("0.3703701"), currency="USD", ...)
```

---

## The no-cents rule

There are no minor units anywhere in this module, and no integer money. Modern
prices are decimals of arbitrary scale: 0.30 per million input tokens is
0.0000003 per token; a nanodollar is `1e-9` and a picodollar `1e-12`. An
integer-cents representation cannot express any of them without loss.

Every amount is an exact `Decimal`, computed in `PRICING_CONTEXT` (50
significant digits) and stored in a `NUMERIC(38, 18)` column through
[`MoneyField`](fields.md#1-moneyfield). Nothing rounds for presentation until a
human reads it: `round_for_display` is the only rounding function in the module,
it is named for what it is, and it is never called on the path that computes or
stores a charge.

The one place an amount changes at all before a human sees it is the ledger
boundary, because a 50-digit amount and an 18-place column are not the same
thing. [`quantize_for_ledger`](#the-storage-contract) is that decision, in one
place, and `ChargeRecord.from_charge` is its only caller; the `Charge` it came
from keeps every digit.

### Why there is no `Money` class

An amount is fully described by an exact `Decimal` and an ISO currency code, and
both already travel together on every structure that carries one (`Charge`,
`ChargeRecord`, a rate card priced in one currency). A `Money` value type would
add a wrapper to unwrap at every ORM boundary, serializer and template filter,
and would invite operator overloads that silently mix currencies. Mixing is
prevented where it can actually be checked -- at the rating call, which takes one
`currency` and refuses to combine charges across cards. Amounts stay `Decimal` +
`str`, and the `str` is not free text: the [currency authority](#currencies)
decides which codes exist.

## Currencies

`hyperdjango.currency` is the one place a currency code is known or refused.
Its table is the ISO 4217 list of circulating currencies, each with its minor
units (the decimal places a person reads it to), pinned for the process:

```python
from hyperdjango.currency import currency_of

usd = currency_of("USD")  # Currency(code="USD", minor_units=2)
currency_of("JPY").minor_units  # 0
currency_of("KWD").minor_units  # 3
currency_of("usd")  # UnknownCurrencyError: 'usd' is not an ISO 4217 currency code ...
```

Everything that names a currency routes through it, and refuses a code it does
not know by name, at construction:

| Names a currency                  | What happens to it                                                |
| --------------------------------- | ----------------------------------------------------------------- |
| `RateCard(entries, currency=)`    | resolved; the card holds the authority's own code string          |
| `Instrument(..., currency=)`      | resolved, the same way                                            |
| `Schedule(currency, ...)`         | resolved, the same way                                            |
| `summarize_cost(..., currency=)`  | resolved; the display total is rounded to its minor units         |
| `ChargeRecord.currency`           | a `CurrencyField`: every construction and every write is resolved |
| `MoneyField(currency=)`           | resolved where the field is declared                              |

What is refused: lower case (`"usd"`), symbols (`"US$"`), commodities and fund
codes (`XAU`, `XDR`, `CLF`), the test and no-currency codes (`XTS`, `XXX`), and
codes a country has withdrawn (`HRK`, `BGN`, `SLL`, `ZWL`, `ANG`, `CUC`). A
price list in any of them would bill in a currency nobody can be paid in.

Minor units are a **display** fact. Nothing computes or stores in them -- a rate
of 0.30 per million tokens is finer than any currency's minor unit, and the
ledger keeps 18 places whatever the currency. They reach one place:
`round_for_display`.

---

## Price

`Price(amount, per=Decimal(1), unit="", granularity=None)` is a rate: `amount`
currency units per `per` units of `unit`. The pair is kept as written rather
than pre-divided, so a rate card reads the way a pricing page reads and the unit
price is derived exactly on demand. `unit` is a registered unit code when the
entry is bound to a metric, and `granularity` rounds the measured quantity
before it is priced -- see
[Units, metrics and granularity](#units-metrics-and-granularity).

```python
Price.per_unit(Decimal("9.99"), "seats")  # 9.99 per seat
Price.per_thousand(Decimal("2.00"), "requests")  # 2.00 per 1,000 requests
Price.per_million(Decimal("0.30"), "tokens")  # 0.30 per 1M tokens

p = Price.per_million(Decimal("0.30"), "tokens")
p.unit_price  # Decimal("3E-7")
p.amount_for(Decimal(1_234_567))  # Decimal("0.3703701") -- exact
```

`amount_for` computes `amount * quantity / per` rather than
`unit_price * quantity`, so a price whose unit price does not terminate (1.00 per
3 units) still bills whole denominators exactly. `per` must be positive and both
numbers must be finite.

### Token pricing

```python
card = RateCard(
    [
        RateCardEntry(
            "llm", "input_tokens", Price.per_million(Decimal("3.00"), "tokens")
        ),
        RateCardEntry(
            "llm", "output_tokens", Price.per_million(Decimal("15.00"), "tokens")
        ),
        RateCardEntry(
            "llm", "cache_reads", Price.per_million(Decimal("0.30"), "tokens")
        ),
    ],
    currency="USD",
)
card.amount_for("llm", "output_tokens", Decimal(1))  # Decimal("0.000015")
```

### Seat pricing

```python
seats = RateCard(
    [RateCardEntry("plan", "seats", Price.per_unit(Decimal("12.00"), "seats"))],
    currency="USD",
)
seats.amount_for("plan", "seats", Decimal(7))  # Decimal("84.00")
```

---

## Tiers

A rate card entry carries either one `Price` or a list of `Tier` bands.
`Tier(up_to, price)` bounds a band inclusively; the last band may pass
`up_to=None` for "everything above".

`TierMode` decides how a quantity spanning several bands is priced:

| Mode                 | Meaning                                                                              |
| -------------------- | ------------------------------------------------------------------------------------ |
| `TierMode.GRADUATED` | Each band is priced at its own rate and the bill is the sum (the tax-bracket shape). |
| `TierMode.VOLUME`    | The whole quantity is priced at the rate of the band the total lands in.             |

```python
from hyperdjango.pricing import RateCardEntry, Tier, TierMode

tiered = RateCardEntry(
    "api",
    "calls",
    tiers=(
        Tier(Decimal(1_000), Price.per_unit(Decimal("0.10"))),
        Tier(Decimal(5_000), Price.per_unit(Decimal("0.05"))),
        Tier(None, Price.per_unit(Decimal("0.01"))),
    ),
    mode=TierMode.GRADUATED,
)

tiered.amount_for(Decimal(1_500))  # 1000*0.10 + 500*0.05 = Decimal("125.00")
tiered.unit_price_at(Decimal(2_000))  # Decimal("0.05")
```

The same bands under `TierMode.VOLUME` bill 1,500 calls at `1500 * 0.05 = 75.00`.
Graduated totals are monotonic in quantity and continuous at every band
boundary: crossing a boundary changes the slope, never the total.

---

## Rate cards and effective dates

A `RateCard` is an immutable set of entries priced in one currency. Each entry
may carry `effective_from` (inclusive) and `effective_until` (exclusive) as
timezone-aware UTC datetimes, so consecutive prices share a boundary instant
without overlapping. When several entries cover the same instant, the one with
the latest `effective_from` wins -- a new price simply shadows an open-ended
older one.

```python
from datetime import UTC, datetime

cutover = datetime(2026, 7, 1, tzinfo=UTC)
card = RateCard(
    [
        RateCardEntry(
            "llm",
            "input_tokens",
            Price.per_million(Decimal("0.30"), "tokens"),
            effective_until=cutover,
        ),
        RateCardEntry(
            "llm",
            "input_tokens",
            Price.per_million(Decimal("0.25"), "tokens"),
            effective_from=cutover,
        ),
    ],
    currency="USD",
)

card.price_for("llm", "input_tokens", datetime(2026, 1, 1, tzinfo=UTC))  # 0.30 per 1M
card.price_for("llm", "input_tokens", cutover)  # 0.25 per 1M
```

| Method                                       | Returns                                 |
| -------------------------------------------- | --------------------------------------- |
| `entry_for(meter, dimension, at)`            | The `RateCardEntry` in force, or `None` |
| `price_for(meter, dimension, at)`            | The flat `Price` in force, or `None`    |
| `amount_for(meter, dimension, quantity, at)` | Exact cost, flat or tiered, or `None`   |

`price_for` returns `None` for a tiered entry -- tiers have no single price; use
`entry_for(...).amount_for(quantity)` instead.

---

## Rating usage

`rate(source, card, *, currency, ...)` turns usage into `Charge` lines with
exact, unrounded amounts. `source` is a
[`UsageReport`](metering.md) -- its meter, account and period are carried onto
each charge -- or an iterable of `(meter, dimension, quantity)` triples.

```python
charges = rate(report, card, currency="USD")
for charge in charges:
    print(charge.dimension, charge.quantity, charge.unit_price, charge.amount)
```

- Dimensions the card does not price are **skipped**: an unpriced meter is free,
  not an error, so adding a meter never breaks billing for an account whose card
  predates it.
- `currency` must match the card's currency; one rating call never mixes
  currencies.
- Metered counts arrive as floats (exact up to 2^53 for counts) and are converted
  through their string form, so `1234567.0` becomes `Decimal("1234567")` and
  never a binary-float expansion.
- Rating a flat price is linear: rating two quantities separately and adding the
  amounts equals rating their sum.

A `Charge` is frozen and carries `meter`, `dimension`, `account_id`, `quantity`,
`price`, `amount`, `period_start`, `period_end`, `currency`, `unit`, `measured`
and `scale`, plus a `unit_price` property (the last three are set by a
metric-bound or granular entry -- see
[Units, metrics and granularity](#units-metrics-and-granularity)).

---

## Adding amounts

```python
from hyperdjango.pricing import total

invoice_total = total(charges)  # exact, under the pricing context
subtotal = total([charge_a.amount, charge_b.amount])
```

Sum amounts with `total`, never with `+`. Python's `+` on `Decimal` runs in the
thread's default context of 28 significant digits; a per-token line added to a
per-trillion line can need more and silently loses its trailing digits. `total`
adds under the 50-digit pricing context, so the sum of two ratings equals the
rating of their sum.

`total` refuses charges in two different currencies, naming both, the same way
`rate` refuses a currency that does not match its card -- there is no exchange
rate in this module, and a number that is part euros and part dollars is not a
total of anything. A caller holding several currencies owns the grouping:

```python
due = {
    code: total([c for c in charges if c.currency == code])
    for code in {charge.currency for charge in charges}
}
```

A bare `Decimal` carries no currency and sums into whatever the `Charge` items
declare, so passing amounts rather than charges is how a caller says it has
already checked.

## Display rounding

```python
from hyperdjango.currency import currency_of
from hyperdjango.pricing import round_for_display

round_for_display(Decimal("0.3703701"), currency_of("USD"))  # Decimal("0.37")
round_for_display(Decimal("1234.5"), currency_of("JPY"))  # Decimal("1234")
round_for_display(Decimal("1.23456"), currency_of("KWD"))  # Decimal("1.235")
round_for_display(Decimal("118.21394"), 4)  # Decimal("118.2139"), a rate, not money
```

This is the only rounding function in the module and the only place a money value
loses digits. Call it when rendering an invoice line, a dashboard figure or a
payment-processor request -- never before storing a charge, and never between two
arithmetic steps, because rounding twice compounds the error.

It uses `ROUND_HALF_EVEN` (banker's rounding): unbiased over many lines, so a long
invoice's rounded total does not drift upward the way `ROUND_HALF_UP` makes it.
For an amount in a currency, pass the `Currency`: the places are its minor
units from the [currency authority](#currencies), so no caller states a number
of places and nothing assumes a currency has two. An `int` is a number of
places, for a figure that is not an amount in a currency (a rate per day shown
to four places). There is no default.

Any finite amount rounds, at any magnitude. `Decimal.quantize` refuses when the
result would carry more significant digits than its context allows, so a fixed
context puts a ceiling on what can be displayed -- 28 digits under the thread
default, 50 under `PRICING_CONTEXT`. Neither ceiling describes anything real,
because the quantized value is exactly representable either way, so the
precision comes from the value's own digits instead.

### Presenting a cost

A service quotes from a `PriceList` -- a rate card, ready to cost usage:

```python
from hyperdjango.pricing import PriceList

PRICES = PriceList(card)
summary = PRICES.cost(usage)  # a UsageReport or (meter, dimension, quantity) triples
summary.amount  # the exact total
summary.display  # the same total, rounded once to the card currency's minor units
summary.to_json()  # every figure as its exact decimal string
```

`PriceList.currency` is the card's `Currency` from the authority;
`summarize_cost(charges, currency=...)` is the same presentation for charges
already rated.

A price list built from stored rows is built once and shared: keep it in a
`BuildOnceCache` (`hyperdjango/buildonce.py`) keyed by the database the rows
were read from (`cache.on(db)`) and their immutable id, as the marketplace
keeps each offer's cards. The cache pins the list
together with everything a cost reads through it -- the card, its entries,
their prices and amounts -- so every request thread reads one list without
writing a shared reference count, and each thread computes in its own copy of
`PRICING_CONTEXT` (`pricing_context()`), so a rounding's `Inexact` flag is never
a write every thread makes to one object. Measured at eight threads against the
machine's control (`benchmarks/scaling`, the `pricing_*` rows): a shared
list's `cost` 38 % before, 115 % after; the marketplace's quote over 100 cached
offers 2.27x to 4.77x its one-thread rate.

---

## The storage contract

```python
from hyperdjango.pricing import LEDGER_SCALE, quantize_for_ledger

quantize_for_ledger(Decimal("1.00") / 3)  # Decimal("0.333333333333333333")
```

A unit price that does not terminate -- 1.00 per 3 units, a rate per 6 hours --
computes to 50 significant digits, and the ledger's columns hold `LEDGER_SCALE`
(18) decimal places. `quantize_for_ledger` is where that difference is settled,
half-even at the columns' own scale, and `ChargeRecord.from_charge` applies it to
`quantity`, `unit_price` and `amount` alike so one row's three numbers are all at
one scale.

What it costs is stated rather than hidden. Below `1e-18` per unit there is no
column to hold the value, so a rate that fine quantizes toward zero; the `Charge`
still carries every digit, and a caller needing more resolution than the ledger
holds keeps the `Charge`. An amount wider than the columns' 20 integer digits is
refused by name rather than surfacing later as a `NUMERIC` overflow.

`LEDGER_DIGITS` and `LEDGER_SCALE` declare the columns as well as the
quantization, so the two cannot drift apart.

---

## The charge ledger

`ChargeRecord` is a minimal stored charge line and the ledger services bind to
for cost display. Every numeric column is `NUMERIC`: `amount` through
`MoneyField`, `quantity` and `unit_price` as `Decimal` columns of the same
precision. The row's `currency` column is authoritative for the amount.

```python
from hyperdjango.pricing import ChargeRecord, ensure_pricing_tables, rate

await ensure_pricing_tables()

for charge in rate(report, card, currency="USD"):
    record = ChargeRecord.from_charge(
        charge, idempotency_key=f"{charge.account_id}/{period}/{charge.dimension}"
    )
    await record.save()
```

| Column                       | Type              | Notes                                           |
| ---------------------------- | ----------------- | ----------------------------------------------- |
| `account_id`                 | `text`            | Whatever account scheme the caller uses         |
| `meter`, `dimension`         | `text`            | Matches the metering names                      |
| `quantity`, `unit_price`     | `numeric(38, 18)` | Exact                                           |
| `amount`                     | `numeric(38, 18)` | `MoneyField(allow_negative=True)`               |
| `currency`                   | `text`            | Authoritative for `amount`                      |
| `period_start`, `period_end` | `timestamptz`     | From the usage report                           |
| `idempotency_key`            | `text` unique     | Re-rating a period does not double-bill         |
| `created_at`, `updated_at`   | `timestamptz`     | [`TimestampMixin`](models.md), like every model |

`amount` allows negatives: credits, refunds and adjustments are negative lines in
the same ledger rather than a parallel table with its own sign convention.

The table is [append-only](models.md#metaappend_only-database-enforced-immutability)
at the database tier: `Meta.append_only = True` puts a trigger on it that refuses
UPDATE and DELETE from the ORM, from a stray `.update()`, and from a hand SQL
session alike. That is what makes the correction discipline true rather than
merely intended -- a charge that was wrong is corrected by a new line, and what
was billed cannot be rewritten afterwards. On a table that never updates,
`created_at` and `updated_at` stay equal for the life of the row.

---

## Windowed accrual

`hyperdjango.accrual` reads a recurring price -- rent per month, groceries per
week -- as an amount owed over a billing window, accrued continuously. The rate
is derived from the window, so the integral over the window is the posted
amount exactly:

```
rate(k)       = amount / (end(k) - start(k))
accrued(k, t) = amount * (t - start(k)) / (end(k) - start(k))
```

A 28-day February does not change the rent; it changes the density. Rates jump
at window boundaries; posted amounts never change.

```python
from datetime import UTC, date, datetime
from decimal import Decimal
from hyperdjango.accrual import (
    CalendarMonth,
    FixedDays,
    Instrument,
    IsoWeek,
    Polarity,
    Schedule,
    fraction_to_decimal,
)
from hyperdjango.civil import Weekday
from hyperdjango.pricing import round_for_display

household = Schedule(
    "USD",
    (
        Instrument("rent", Decimal("2000.00"), CalendarMonth()),
        Instrument("phone", Decimal("100.00"), CalendarMonth()),
        Instrument("saas", Decimal("9.99"), CalendarMonth()),
        Instrument("groceries", Decimal("300.00"), IsoWeek(anchor=Weekday.MONDAY)),
    ),
)

state = household.at(datetime(2026, 2, 14, 12, tzinfo=UTC))
round_for_display(
    fraction_to_decimal(state.net_rate_per_day), 4
)  # Decimal("-118.2139")
state.instrument("rent").rate_per_day  # Fraction(-500, 7) — exactly 2000/28
state.committed  # still owed to each open window's end
household.at(datetime(2026, 3, 14, 12, tzinfo=UTC))  # nets -110.9213/day: 2000/31

household.forecast(start, end).total  # boundary-walking exact integral
household.posted_in_year(2026).total  # Decimal("-40919.88"): 12 months + 52 weeks
```

On 2026-02-14T12:00Z:

| Instrument | Window          | Days | USD/day       |
| ---------- | --------------- | ---- | ------------- |
| rent       | Feb 1 -> Mar 1  | 28   | -71.4286      |
| phone      | Feb 1 -> Mar 1  | 28   | -3.5714       |
| saas       | Feb 1 -> Mar 1  | 28   | -0.3568       |
| groceries  | Feb 9 -> Feb 16 | 7    | -42.8571      |
| **net**    |                 |      | **-118.2139** |

| Type                                                   | Role                                                                                                 |
| ------------------------------------------------------ | ---------------------------------------------------------------------------------------------------- |
| `Window`                                               | One half-open `[start, end)`, held in UTC; refuses a zero/negative length and naive times            |
| `CalendarMonth`, `IsoWeek`, `SemiMonthly`, `FixedDays` | How windows tile time, each at local midnight in `zone=` (default `"UTC"`)                           |
| `Instrument(name, amount, tiling, polarity, currency, effective_from, effective_until)` | An exact `Decimal` amount per window; `Polarity.EXPENSE` accrues negative, `Polarity.INCOME` positive; in force over `[effective_from, effective_until)` (open when `None`) |
| `Schedule(currency, instruments)`                      | `instruments` is a tuple; `at(t)`, `forecast(a, b)`, `boundaries(a, b)`, `posted_total(a, b)`, `posted_in_year(year, zone)`, `instrument(name, at)` (the version in force) |

Tilings answer `window_containing(t)`, `next_boundary(t)` (first boundary after
`t`) and `previous_boundary(t)` (last boundary at or before `t`). A
`SemiMonthly` month is `[1st, 16th)` and `[16th, next 1st)`. A `FixedDays`
tiling extends both ways from its epoch.

**Time zones.** A tiling in `zone="America/New_York"` puts its boundaries at New
York midnight: March 2026 there is 31 days less an hour and November 30 days
plus one, and each closes on its amount. Every instant is normalized to UTC
before any arithmetic.

**Prices change over time.** A recurring price is dated the way a rate-card
entry is: `effective_from` (inclusive) and `effective_until` (exclusive), open
when `None`. A new price is a second instrument of the same name, effective
from where the old one ends:

```python
from datetime import UTC, datetime
from decimal import Decimal
from hyperdjango.accrual import CalendarMonth, Instrument, Schedule

cutover = datetime(2026, 7, 1, tzinfo=UTC)
PLAN_PRICES = Schedule(
    "USD",
    (
        Instrument("pro", Decimal("49.00"), CalendarMonth(), effective_until=cutover),
        Instrument("pro", Decimal("59.00"), CalendarMonth(), effective_from=cutover),
    ),
)
```

Both bounds of a version must be window **boundaries of its own tiling**, and
two versions of one name may not be in force at the same instant; either is
refused at construction, naming the window the bound falls inside or both
spans. The rule is what keeps a window to one price: every window lies wholly
inside one version, so a re-close of a window already sold rates it at the
price it was sold at, however late. It is also how a tiling or a zone changes:
end the old version on one of its boundaries and start a new version, on the
new tiling, on one of its own. Where one instant is a boundary of both (the 1st
of a month for a monthly and a 30-day tiling anchored there) the two tile
without a gap; where none is (a UTC month and a New York month), the stretch
between the old version's end and the new one's start has no price and bills
nothing. Every `Schedule` reading — `at`, `forecast`, `boundaries`,
`posted_total` — uses the version in force at the instant it reads.

**Exactness.** Amounts go in as `Decimal` (a float is refused) and posted totals
come out as `Decimal`. Everything proportional to time is a `Fraction`, with
time counted in exact microseconds: `2000/28 days` has no finite decimal form,
and a 50-digit `Decimal` rate would make "the accrual at a window's end is the
amount" and "a forecast split at a boundary sums to the whole" merely close.
With `Fraction` they are equalities. `fraction_to_decimal` converts a rational
in `PRICING_CONTEXT` -- a closed window converts digit for digit -- for
`round_for_display` to show or `quantize_for_ledger` to store. There is no
integer money here either. An amount must fit the charge ledger's
`NUMERIC(38, 18)` exactly -- fewer than 20 integer digits and at most 18
decimal places (`accrual.check_amount`) -- which is what makes "digit for
digit" true: anything larger or finer is refused at construction.

A schedule refuses instruments in two currencies and two versions of one name
in force at once. Posted totals count the windows that open in the span -- a
year of Monday weeks is 52 or 53 postings, never a mean year.

**Refusals and bounds.** Wrong types are `TypeError` (a float amount, a
`datetime` as a `FixedDays` epoch, a list of instruments); refused values are
`ValueError`. A window that would open or close outside years 1..9999 is
`civil.CalendarRangeError`. `FixedDays.days` is at most `FIXED_DAYS_MAX`
(36,525). A range walk -- `Tiling.windows`, and through it `boundaries`,
`forecast` and `posted_total` -- visits at most `TILING_MAX_WINDOWS` (1,200, a
century of months) and refuses a longer range by name; walk it in pieces.

## Weekly windows in a local zone

`hyperdjango.windows` answers "is this instant inside 09:00-17:00 weekdays, New
York time?" -- the recurring window a rate card or predicate references. A
`WeeklyWindow` is a set of `WeeklySpan`s on the local week, each half-open
`[day time, day time)`, evaluated by the instant's local minute of the week
(Monday 00:00 = 0, up to 10080) — `hyperdjango.civil.wall_minute_of_week`, the
one formula. In SQL the same number is
`(EXTRACT(ISODOW FROM ts AT TIME ZONE tz) - 1) * 1440 + EXTRACT(HOUR FROM ts AT TIME ZONE tz) * 60 + EXTRACT(MINUTE FROM ts AT TIME ZONE tz)`
(ISODOW counts Monday as 1, so subtract one), and `weekly_minutes` is the
window as merged `[start, end)` minute ranges, so a table of those ranges and
this module agree minute for minute.

```python
from datetime import UTC, datetime, time
from hyperdjango.civil import Weekday
from hyperdjango.windows import (
    NoWindow,
    WeeklySpan,
    WeeklyWindow,
    WindowChoice,
    WindowedChoice,
    WindowMatch,
)

weekdays = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)
peak = WeeklyWindow(
    "peak", "America/New_York", WeeklySpan.every(weekdays, time(9), time(17))
)
off_peak = WeeklyWindow(
    "off-peak",
    "America/New_York",
    WeeklySpan.every(weekdays[:4], time(17), time(9))  # overnight spans
    + (WeeklySpan(Weekday.FRIDAY, time(17), Weekday.MONDAY, time(9)),),  # week wrap
)
cards = WindowedChoice(
    (WindowChoice(peak, "card-peak"), WindowChoice(off_peak, "card-off-peak"))
)

cards.covers_week  # True: the windows partition the week
match = cards.pick(datetime(2026, 3, 9, 20, 59, tzinfo=UTC))  # 16:59 EDT
isinstance(match, WindowMatch) and match.value  # "card-peak"
cards.pick(datetime(2026, 3, 9, 21, 1, tzinfo=UTC))  # 17:01 EDT -> off-peak
cards.next_change(datetime(2026, 3, 9, 20, 59, tzinfo=UTC))  # 21:00Z: 17:00 EDT
peak.next_change(datetime(2026, 3, 9, 21, 1, tzinfo=UTC))  # Tue 13:00Z: 09:00 EDT
```

A week earlier, 17:00 ET is 22:00Z; the window moves with the zone, not with
UTC.

| Type                                     | Role                                                                                                           |
| ---------------------------------------- | -------------------------------------------------------------------------------------------------------------- |
| `WeeklySpan(start_day, start, end_day, end)` | One `[start, end)` span of the local week; may cross midnight or Sunday -> Monday. `WeeklySpan.every(days, start, end)` builds one per day (overnight when `end <= start`) |
| `WeeklyWindow(name, zone, spans, exceptions=())` | `contains(t)`, `contains_minute(m)`, `next_change(t)`, `ranges_on(d)`, `weekly_minutes`, `length_minutes`, `exception_dates` |
| `WindowedChoice(choices)`                | `WindowChoice(window, value)`s in one zone, no two sharing a minute; `pick(t)`, `next_change(t)`, `covers_week` |
| `WindowMatch` / `NoWindow`               | What `pick` returns: the containing window and its value, or an explicit "no window" -- never a default        |
| `civil.minute_of_week(t, zone)`          | The local minute of the week `t` reads in `zone`; seconds floored                                               |

**Daylight saving: the wall clock the instant reads decides.** Containment is the
local minute the instant actually shows under the offset in force at that
instant. On a spring-forward day local 02:00-02:59 does not exist: a span inside
it is not open that day, and a span starting inside it (02:30 -> 04:00) opens at
the transition. On a fall-back day 01:00-01:59 occurs twice, and a span covering
01:30 is open during both occurrences. `next_change(t)` -- the next instant
containment flips, which a router or forecaster needs -- accounts for both: it
is the next span boundary on the wall clock, or an offset transition at which
the wall clock jumps across one.

**A wall time as a boundary: `ZoneClock.at_or_after(wall)`.** The first
instant whose reading is `wall` or later: a wall time the clock shows is its
first reading (the earlier one across a fall back), and one a jump forward
skips is the instant of that jump. It is exactly where a span starting at
`wall` opens on every day, so a boundary computed from a wall time (a shift
handoff, a deadline "at 09:00 local") and a window edge at the same wall time
never disagree. `ZoneClock.instant(wall)` is the RFC 5545 / PEP 495 reading
instead -- a skipped time at the offset before the jump, so New York's
skipped 02:30 is 03:30 EDT -- and is what to use when converting a wall clock
someone wrote down, not when tiling time.

**Refusals.** A span whose start equals its end, a span time with seconds or a
zone, an unknown zone, a window with no spans, two spans of one window sharing a
minute (both named), a naive instant. `WindowedChoice` refuses overlapping
windows (both named), duplicate window names, and windows in different zones --
windows in two zones overlap on some dates and not others, so nothing at
construction could prove them disjoint. Windows are authored input, so their
size is bounded and more is refused by name: `WINDOW_MAX_SPANS` (672) weekly
spans and `WINDOW_MAX_EXCEPTIONS` (1,096) exceptions per window,
`EXCEPTION_MAX_SPANS` (96) spans per exception, `CHOICE_MAX_WINDOWS` (32)
windows and `CHOICE_MAX_EXCEPTION_DATES` (2,048) exception dates per choice.
An instant whose wall clock would fall outside years 1..9999 is
`civil.CalendarRangeError`. Wrong types are `TypeError`, refused values
`ValueError`, in `accrual` and `windows` alike.

**Cost.** Wall clocks and offset changes are read from each zone's
`civil.ZoneClock`: per-month offset tables built once per (zone, month) and
shared by every thread, answering exactly what `astimezone` answers. `contains`
and `pick` do not slow down as threads are added, and `next_change` costs
lookups near the answer, never work proportional to how far ahead it is -- a
pop-up opening fifty years out reads a handful of tables, and a zone that never
changes offset (UTC, Asia/Tokyo) answers from empty ones.

### Dated exceptions: holidays, extra openings, replaced days

A window's `exceptions` override its weekly pattern for whole local calendar
dates in the window's zone (local 00:00 up to the next local 00:00). A date with
no exception reads the weekly pattern exactly as before; a weekly span running
over midnight into or out of an exception date is cut at that midnight.

```python
from datetime import UTC, date, datetime, time
from hyperdjango.civil import Weekday
from hyperdjango.windows import (
    DaySpan,
    WeeklySpan,
    WeeklyWindow,
    WindowChoice,
    WindowedChoice,
    WindowException,
)

weekdays = (
    Weekday.MONDAY,
    Weekday.TUESDAY,
    Weekday.WEDNESDAY,
    Weekday.THURSDAY,
    Weekday.FRIDAY,
)
memorial_day = date(2026, 5, 25)
peak = WeeklyWindow(
    "peak",
    "America/New_York",
    WeeklySpan.every(weekdays, time(9), time(17)),
    exceptions=(
        WindowException.closed(memorial_day),  # a holiday
        WindowException.open_extra(date(2026, 5, 30), DaySpan(time(10), time(14))),
        WindowException.replace(date(2026, 7, 3), DaySpan(time(9), time(13))),
    ),
)
off_peak = WeeklyWindow(
    "off-peak",
    "America/New_York",
    WeeklySpan.every(weekdays[:4], time(17), time(9))
    + (WeeklySpan(Weekday.FRIDAY, time(17), Weekday.MONDAY, time(9)),),
    exceptions=(
        WindowException.replace(memorial_day, DaySpan(time(0), time(0))),  # all day
        WindowException.replace(
            date(2026, 5, 30), DaySpan(time(0), time(10)), DaySpan(time(14), time(0))
        ),
        WindowException.replace(
            date(2026, 7, 3), DaySpan(time(0), time(9)), DaySpan(time(13), time(0))
        ),
    ),
)
cards = WindowedChoice(
    (WindowChoice(peak, "card-peak"), WindowChoice(off_peak, "card-off-peak"))
)

cards.pick(
    datetime(2026, 5, 25, 20, 59, tzinfo=UTC)
).value  # 16:59 EDT, holiday: "card-off-peak"
peak.next_change(
    datetime(2026, 5, 22, 21, 1, tzinfo=UTC)
)  # Tue 13:00Z: the holiday is skipped
peak.ranges_on(date(2026, 5, 30))  # ((600, 840),): the extra Saturday
cards.covers_week  # True: every minute of every date
```

| Kind         | Built with                                  | That date                                                                 |
| ------------ | ------------------------------------------- | ------------------------------------------------------------------------- |
| `CLOSED`     | `WindowException.closed(d)`                 | Closed all day                                                            |
| `OPEN_EXTRA` | `WindowException.open_extra(d, *spans)`     | The weekly pattern plus the spans; a span sharing a minute with it is refused |
| `REPLACE`    | `WindowException.replace(d, *spans)`        | Exactly the spans                                                         |

A `DaySpan(start, end)` is wall-clock time on its date and never crosses
midnight: `end` 00:00 is the midnight that ENDS the date, so
`DaySpan(time(0), time(0))` is the whole date. `ranges_on(d)` gives a window's
open minute-of-day ranges on any date; `exception_dates` lists the dated ones.
`contains_minute(m)` stays the weekly pattern -- a minute of the week names no
date.

`contains`, `next_change` and `pick` see exceptions, and `next_change` finds a
change at an exception boundary exactly, including the local midnight where an
exception date starts or ends (`WindowException.closed` on a Monday for a
window open Sunday night closes it at Monday 00:00). The DST rule is the same
on an exception date: on 2026-03-08 a replaced span `02:15 -> 02:45` never
opens, and on 2026-11-01 an extra `01:30 -> 01:45` is open in both
occurrences of the repeated hour. A zone that changes offset at midnight
(America/Santiago) meets the exception date's midnight at the instant the wall
clock actually reads it.

Exceptions are dated and finite, so `WindowedChoice` checks them at
construction: two windows disjoint on the weekly pattern that share a minute on
an exception date are refused, naming both windows and the date.
`covers_week` holds only when the weekly patterns partition the week AND every
exception date is fully covered.

**Refusals.** Two different exceptions on one date in one window (both named;
an identical repeat is the same exception), a `DaySpan` whose start equals its
end, one crossing midnight, a span time with a zone or seconds, a `datetime` as
the date (it names an instant, not a local date), `CLOSED` with spans,
`OPEN_EXTRA`/`REPLACE` with none, two spans of one exception sharing a minute,
and an extra opening that overlaps the weekly spans that date. A window may
have no weekly spans when an exception opens it (a pop-up); with neither it is
never open and refused.

---

## Plan prices and proration

A plan's recurring price is an `Instrument` in a price list -- a `Schedule`
whose instruments are named by plan -- with its exact amount per window, its
currency and the tiling its windows follow. Plans themselves carry no price
(`hyperdjango.orgs` never imports pricing); the price list is declared in code
beside the plan registry, bound by plan name.

```python
from decimal import Decimal
from hyperdjango.accrual import CalendarMonth, Instrument, Schedule
from hyperdjango.billing import bind_price_list, close_recurring
from hyperdjango.metering import get_meter_engine, org_account
from hyperdjango.orgs import billable_holdings_source

PLAN_PRICES = Schedule(
    "USD",
    (
        Instrument("starter", Decimal("0.00"), CalendarMonth()),
        Instrument("professional", Decimal("49.00"), CalendarMonth()),
        Instrument(
            "enterprise", Decimal("149.00"), CalendarMonth(zone="America/New_York")
        ),
    ),
)
bind_price_list(PLAN_PRICES)  # what `hyper doctor --category billing` checks

# Bill the windows containing `at` (or overlapping [period_start, period_end)).
close = await close_recurring(
    org_account(org.id),
    billable_holdings_source(org.id),
    PLAN_PRICES,
    period_start=at,
    engine=get_meter_engine(),  # optional: its hooks hear the close
)
```

`billable_holdings_source(org_id)` is where the close gets what the
organization held: its `ACTIVE` subscription periods as plain
`Holding(label=plan, start, end)` values (a `TRIALING` or `PAST_DUE` period
bills nothing). The close does not take a pre-read list. It opens its
transaction, takes one advisory lock per account
(`recurring_close_lock_key(account_id)`), and only then calls the source —
a `HoldingsSource`, any `(start, end, db)` callable — on its own connection for
the whole span it bills. Two closes of one account therefore read and write one
after the other, and the second always rates what the first one's commit left:
a daily sweep that read the old plan just before a customer upgraded cannot
write that plan back over the upgrade's own close. (The close relies on READ
COMMITTED, the platform default, for its read after the lock to see that
commit.) `close_recurring` rates every
(plan, window) the range touches -- each plan's windows on its own tiling --
as the plan's price accrued over exactly the part of the window the plan held
(`Instrument.accrued_in`), and writes one ledger line per plan per window
under the meter `RECURRING_METER` (`"subscription"`), dimension = plan name.
A line's `quantity` is the share of the window held, its `unit_price` the plan
price per window.

Proration is a consequence of that rule, not a separate path:

| What happened                                  | What the window bills                                                                             |
| ---------------------------------------------- | ------------------------------------------------------------------------------------------------- |
| No change                                      | The plan price exactly (a 28-, 29-, 30- or 31-day month alike)                                    |
| Upgrade or downgrade inside the window         | Each plan its share: `price x held / window length`, both lines on the window                     |
| Two changes inside the window                  | The plan held twice: on a first close, one line carrying both stretches; a window already billed in advance keeps its posted line and gains an adjustment per change |
| Change exactly on a boundary                   | Old plan up to it, new plan from it; no zero-length and no zero-amount line                       |
| Change after the window was billed in advance  | The posted line stays; an `ADJUSTMENT` credit for the old plan, a `PERIOD` line for the new one  |
| Trial, then paid                               | Nothing for the trial; the paid plan from its conversion                                          |
| Zoned tiling (New York month)                  | Shares by the window's real seconds -- a DST month is an hour short, and prorates that way        |

Each plan's lines for a window sum to what `Schedule.forecast` integrates for
that plan over the holdings, quantized once at the ledger boundary. Closing is
idempotent: the first line of a (plan, window) is keyed by the account, plan and
window; each adjustment by the total it brings the window to and the lines it
found, so a correction back to an earlier total is its own line rather than a
key collision. A posted line is never edited -- the ledger refuses UPDATE at
the database. A window is rated at the version of its plan's price in force
for it ([Prices change over time](#windowed-accrual)), so shipping a new price
list never re-rates a window already sold.

**Refusals.** `BillingWindowError`: overlapping holdings (which would bill an
instant twice), a naive or inverted range, and a window that overlaps a
differently-bounded window already billed for the same plan — what a tiling
changed in place, instead of as a new version on a boundary, produces.
`ReservedMeterError`: a usage rate card that prices a meter named
`RECURRING_METER`, whose key space and exclusion constraint the plan lines
own.

**What an operator sees.** Every close, usage or recurring, is counted in
`hyperdjango_billing_closes_total{kind="usage"|"recurring", result="wrote"|"unchanged"|"refused"|"error"}`
and every row it wrote in
`hyperdjango_billing_lines_total{kind, line="period"|"adjustment"}`. A close
logs at INFO when it wrote and at DEBUG when it found every line in place, so a
daily sweep of an unchanged month is quiet. `hyper doctor --category billing`
FAILs, naming them, when a plan in the bound `PlanRegistry` has no price in
force in the price list `bind_price_list` declared — the close would bill it
as free without a word.

Close the current window whenever a plan changes (a `subscription_changed`
receiver) and on a schedule at each window's start: advance billing posts the
whole window on the holding as it then stands, and a later change inside it is
settled by the adjustment above. A close that fails in the receiver does not
undo the change — it committed first and is what the organization is entitled
to — so the scheduled close is what reconciles it: HyperTicket
(`services/hyperticket/billing.py`) closes every organization's month daily,
re-closes the previous month for the first three days of a new one, and
raises `PlanBillingFailed` naming each organization whose close failed (after
billing the rest), so the scheduled task is recorded as failed.

---

## Units, metrics and granularity

A price can be per ANY unit: tokens, characters, seconds or hours of audio,
the router's measured wall time of a request, GPU seconds, bytes, images —
and reasoning tokens can be priced apart from content tokens. Three pieces
make that exact:

| Piece | Module | What it knows |
| --- | --- | --- |
| Dimensions and units | `hyperdjango.units` | what is counted, its one canonical base unit, and every named unit's exact factor |
| Metric adapters | `hyperdjango.metrics_catalog` | one billable quantity described completely: code, dimension, reporting unit, direction, who measures it, hostile-input bound, sum relations |
| Metric-bound prices | `hyperdjango.pricing` | `RateCardEntry(..., metric=)` converts the metric's canonical quantity into the price's unit, then applies the price's granularity |

### Dimensions and units

Each `Dimension` names a base unit, and each `Unit` states as an exact
`Fraction` how many base units one of it is. The built-in dimensions:

| Dimension | Base | Units |
| --- | --- | --- |
| `count` | `units` | `units`, `K_units`, `M_units` |
| `tokens` | `tokens` | `tokens`, `K_tokens`, `M_tokens` |
| `characters` | `characters` | `characters` (`chars`), `K_characters`, `M_characters` |
| `duration` | `s` | `ns`, `us`, `ms`, `s`, `min`, `h` |
| `data` | `B` | `bit`, `B`, `kB` (`KB`), `MB`, `GB`, `TB`, `PB`, `KiB`, `MiB`, `GiB`, `TiB`, `PiB` |
| `images` | `images` | `images`, `K_images` |
| `requests` | `requests` | `requests` (`calls`), `K_requests`, `M_requests` |

**Data size naming.** SI prefixes are decimal and IEC prefixes are binary:
`KB` = `kB` = 1000 B, `MB` = 10^6 B, `GB` = 10^9 B; `KiB` = 1024 B,
`MiB` = 1024^2 B, `GiB` = 1024^3 B. `KB` never means 1024 here.

**Exactness.** A quantity is an `int`, a finite `Decimal`, a `Fraction` or a
decimal string; a `float` or `bool` is refused by name (`InexactQuantity`).
Every unit's factor divides only by 2s and 5s, so a quantity in any unit has
an exact decimal CANONICAL form: 1234 ms is `Decimal("1.234")` s, one bit is
`Decimal("0.125")` B. The other direction need not terminate (100 s is 1/36 h),
so `convert()` answers a `Fraction` — and pricing never needs one, because it
scales the price into canonical units instead. Converting between dimensions
is refused by name (`IncompatibleUnits`). Hostile shapes — more than 40
significant digits, magnitudes outside 1e-40…1e40, strings over 64
characters — are refused before any arithmetic (`QuantityOutOfBounds`).

```python
from decimal import Decimal
from hyperdjango.units import convert, to_base

to_base(Decimal(1234), "ms")  # Decimal("1.234") -- seconds
convert(90, "min", "h")  # Fraction(3, 2)
convert(1, "s", "tokens")  # IncompatibleUnits: 's' (duration) to 'tokens' (tokens)
```

Applications add their own with `register_dimension(dimension, units)` and
`register_unit(unit)`; both follow the `hyperdjango.extensions.Registry`
duplicate policy.

### Metric adapters

A `MetricAdapter` describes one billable quantity, and `register_metric`
puts it on the catalog (`METRICS`). The built-ins:

| Code | Dimension | Reports in | Direction | Measured by | Relation |
| --- | --- | --- | --- | --- | --- |
| `requests` | requests | requests | internal | platform | |
| `cached_tokens_in` | tokens | tokens | input | provider | |
| `cache_write_tokens_in` | tokens | tokens | input | provider | |
| `uncached_tokens_in` | tokens | tokens | input | derived | the remainder of `tokens_in` |
| `tokens_in` | tokens | tokens | input | provider | = `uncached_tokens_in` + `cached_tokens_in` + `cache_write_tokens_in` |
| `content_tokens_out` | tokens | tokens | output | provider | |
| `reasoning_tokens` | tokens | tokens | output | provider | |
| `tokens_out` | tokens | tokens | output | provider | = `content_tokens_out` + `reasoning_tokens` |
| `tokens` | tokens | tokens | internal | derived | = `tokens_in` + `tokens_out` |
| `characters_in` / `characters_out` | characters | characters | in / out | router | |
| `audio_in_duration` / `audio_out_duration` | duration | s | in / out | provider | |
| `request_duration` | duration | ms | internal | router | dispatch → last token |
| `queue_duration`, `route_duration` | duration | us | internal | router | |
| `ttfb_duration`, `ttft_duration`, `ttft_content_duration` | duration | us | internal | router | |
| `client_duration` | duration | us | internal | router | |
| `gpu_time` | duration | s | internal | provider | |
| `images_in` / `images_out` | images | images | in / out | provider | |

`tokens_in` is every input token, cached ones included. Its one derived part,
`uncached_tokens_in`, is a REMAINDER: a derived metric with no parts of its
own, never reported, that is whatever of the total the cache parts a report
states leave — a cache part the report does not state counts none of it (an
unreported cache read is ordinary input), and parts past the total are
refused by name. A card that prices cache reads apart prices
`uncached_tokens_in` beside them, never `tokens_in` (that bills every cached
token twice; the marketplace refuses such a card at publish).

`request_duration` is the upstream wall time: from the router's dispatch to
the last generated token (or the terminal failure) — never the router's own
queue. The timing adapters (`queue_duration` … `client_duration`) are what a
router's per-attempt timing block states, in integer microseconds, at most
an hour each; a caller's invariant between them that no sum states (a first
byte after the first token) is refused as `ReportContradiction`.

```python
normalise_usage({"tokens_in": 15_000, "cached_tokens_in": 5_000}).quantities[
    "uncached_tokens_in"
]  # Decimal("10000") -- derived: the cache write, not stated, counts none
```

`normalise_usage(report, units=, reporter=)` turns a raw report into exact
canonical quantities and names every refusal: an unknown code
(`UnknownMetric`), a derived code or one the reporter may not state
(`MetricNotReportable`), a negative, a fraction of a counted unit, a value
past `max_per_report` or finer than a meter's 18 places (`UsageOutOfBounds`),
and parts that do not add up (`RelationMismatch`). A sum relation is checked
when every member is reported and solves for the one member that is missing:

```python
from hyperdjango.metrics_catalog import MeasuredBy, normalise_usage

usage = normalise_usage(
    {"tokens_out": 1200, "reasoning_tokens": 900, "audio_out_duration": 2500},
    units={"audio_out_duration": "ms"},
    reporter=MeasuredBy.PROVIDER,
)
usage.quantities["content_tokens_out"]  # Decimal("300") -- derived
usage.quantities["audio_out_duration"]  # Decimal("2.5") -- seconds
normalise_usage({"tokens_out": 500, "reasoning_tokens": 900})
# RelationMismatch: the reported parts of 'tokens_out' (reasoning_tokens=900)
#                   exceed tokens_out=500
```

Every adapter describes itself: `MetricAdapter.describe()` and
`metric_catalog()` return JSON (stable keys, numbers as exact strings) for a
catalog endpoint, an OpenAPI description or a docs page; `unit_catalog()`
does the same for dimensions and units.

**Metering alignment.** A meter dimension named by a metric code records that
metric's CANONICAL quantity. `MetricAdapter.dimension_spec()` is the
`DimensionSpec` for it (its unit is the canonical unit code),
`NormalisedUsage.meter_values()` is the mapping `MeterEngine.record` takes,
and `NormalisedUsage.triples(meter)` is what `rate` takes. The
`TokenMeter` is built this way: its four dimensions are the specs of the
`requests`, `tokens_in`, `tokens_out` and `tokens` adapters, and its card's
entries are bound to `tokens_in` and `tokens_out`.

### Prices in any unit

Bind an entry to a metric — `RateCardEntry(meter, dimension, price, metric=code)`,
or `RateCardEntry.for_metric(meter, code, price)` when the dimension is named by
the metric — and write the price in any unit of the metric's dimension. The
entry converts the canonical quantity exactly: rating computes
`amount × quantity / (per × factor)` in the pricing context, one division, so a
per-hour price rated from seconds is as exact as a per-second one.

```python
card = RateCard(
    [
        RateCardEntry.for_metric(
            "media", "audio_in_duration", Price(Decimal("0.36"), unit="h")
        ),
        RateCardEntry.for_metric(
            "media", "reasoning_tokens", Price(Decimal("4.00"), unit="M_tokens")
        ),
    ],
    currency="USD",
)
usage = normalise_usage(
    {"audio_in_duration": 5_400_000}, units={"audio_in_duration": "ms"}
)
charge = rate(usage.triples("media"), card, currency="USD")[0]
charge.quantity, charge.unit, charge.amount  # Decimal("5400"), "s", Decimal("0.54")
charge.unit_price  # Decimal("0.0001") -- per second, so quantity × unit_price = amount
```

Tier bounds on a metric-bound entry are written in the price's unit ("the
first 10 h"), like the prices; every tier of one entry shares one unit and one
granularity. An unknown metric, an unknown unit or a unit of another dimension
is refused when the card is built. A `float` quantity is refused when rating a
metric-bound entry. An entry with no `metric` keeps the behaviour every
existing card has: the quantity is taken to be in the price's own unit, and
`unit` may be any label (`"seats"`).

A metric-bound `Charge` carries `unit` (the canonical unit its `quantity` is
in), `measured` (the quantity before granularity, `None` without one) and
`scale` (canonical units per price unit, `None` for 1). `ChargeRecord` stores
the billed canonical quantity and the per-canonical-unit rate, so a ledger row's
`quantity × unit_price` is its `amount`.

### Billing granularity

`Price(..., granularity=Granularity(increment, unit, minimum, rounding, scope))`
states how a MEASURED quantity becomes a BILLABLE one before anything is
multiplied: whole `increment`s (in `unit`, default the price's unit), rounded
`UP` ("per started second"), `DOWN`, `HALF_EVEN`, or `NONE`, and never less
than `minimum` for a use that happened. Zero measured bills zero. A negative
quantity under a granularity is refused (a correction is rated from the
corrected total). Every step is integer arithmetic on the canonical quantity,
so the rule is exact at any size.

```python
from hyperdjango.units import Granularity, GranularityScope

# $0.006 per started second of audio, 1 s minimum: 0.2 s bills 0.006
Price(Decimal("0.006"), unit="s", granularity=Granularity(Decimal(1), "s", Decimal(1)))
# characters per 1K, rounded up: 1001 characters bill 2K
Price(Decimal("0.015"), unit="K_characters", granularity=Granularity(Decimal(1)))
# GPU time in 100 ms increments: 0.101 s bills 0.2 s
Price(Decimal("0.0002"), Decimal(100), "ms", Granularity(Decimal(100), "ms"))
# at least one hour a month, billed by the minute over the period's aggregate
Price(
    Decimal("1.00"),
    unit="h",
    granularity=Granularity(
        Decimal(1), "min", Decimal(60), scope=GranularityScope.PERIOD
    ),
)
```

**Where it applies.** Granularity applies to EACH QUANTITY RATED. Rate one
request's usage and it is per request (the marketplace rates each request); rate
a month's aggregate and it is per month. `GranularityScope` says which the
price means: `USE` (the default) is per use, and rating a `UsageReport` — a
period aggregate — against a `USE` granularity is refused by name, since
rounding the month's sum is not what "per started second of each request" says.
`PERIOD` applies to whatever quantity is rated.

---

## See also

- [Custom Fields](fields.md#1-moneyfield) -- `MoneyField` storage and validation
- [Usage Metering](metering.md) -- where `UsageReport` and `AggregateResult` come from
- [Number Formatting](formats.md) -- locale-aware currency rendering of a rounded amount
