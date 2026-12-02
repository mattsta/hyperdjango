"""Spot prices against a real database: the policy, the one post verb and its
invariants, the board the quote path reads, and the ask on a quote.

Against one database the runner provisions and ``hyper setup`` seeds, in this
process (no server):

  - a policy on globex's llama-3.1-405b offer (request time, 0.0012 per
    second on its card): refused by name for a metric its card does not
    price, a floor above its ceiling, a mode not offered yet, another
    provider's offer (404);
  - posts at instants the test states (``post_tick_held`` under the offer's
    spot lock — the verb's own path, the instant being the one thing the
    platform clock would otherwise decide): the first ask takes effect at
    once; a post inside ``min_interval`` is 429 with the seconds to wait
    (I4); a move past ``max_step_bps`` (I3), above the ceiling or below the
    floor (I2) is refused, never clamped; an increase takes effect
    ``increase_notice`` after it is published and a second increase queues
    behind the first (I5); a decrease takes effect at once and supersedes
    every increase announced (the edge case of the spec); a retry of a key
    with the same prices answers the stored tick, with others 409; a TTL
    past 24 h is refused (I7);
  - the ask a state answers at every instant of the sequence equals the rule
    computed from the tick rows themselves ("in force at t = the highest seq
    whose effective_at ≤ t, unless expired");
  - the database holds I1 and I7 for any writer: a second tick with a seq
    already used, or one living past 24 h, is refused by the table;
  - Hypothesis: concurrent posters on separate connections leave the
    offer's seqs gapless from 1 and ``SpotCurrent.last_seq`` equal to the
    count (I1 under the lock);
  - the quote path: globex's llama-3.1-70b offer with a tick prices its
    lines at the ask (exactly), the posting thread reads its post at once,
    and the view's other offers keep their card prices; ``on_stale =
    unroutable`` with no tick drops the offer (``spot_stale``); ``base``
    sells it at its card; a policy ended leaves the card's prices — and,
    with this thread's board held a second stale, admission
    (``SpotRecheck``) prices the line from the tables now (the card, no
    ask), a lock quoted under the ended policy is
    refused ``offer`` and none is issued on the stale ask; a board past its
    capacity is emptied, its offer generations too;
  - the provider organization's push rate: past ``SPOT_PUSH_RPM`` a push is
    429 with ``Retry-After``;
  - a policy change under notice (acme's reasoner, notice 1 h, ask 2.00
    under a 2.19 card): a second change inside the setting's interval is
    429; a replacement that could sell at the card begins only after the
    notice (the held policy keeps the ask until then) and another change
    meanwhile is 409; a suspension cuts it and cancels the change; after
    it, a change that cannot raise begins at once, the step is measured
    from the old policy's last ask, and an increase owes the old notice
    until it runs out;
  - the tick table's retention is declared on ``expires_at`` (swept 90 days
    after a tick expires; no snapshot references a tick by key);
  - one clock (acme's speech offer): with the platform's clock a day ahead
    of the database, a policy and a post are stamped on it and a quote and
    the fresh read price the offer at that ask; a host a day behind then
    posts 429 for the policy's min_interval (not its skew) and its end of
    the policy finds it and ends it after the notice from the offer's
    latest instant (``spot_now``).

Run:  uv run hyper-test marketplace_spot

Measured peak RSS: about 400 MB in the run JSON (one ``hyper setup``
subprocess, then small pools in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from time import monotonic

from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.locks import locked_key  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.retention import expire, retained_models  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from services.marketplace.accept import (  # noqa: E402
    RequestOrder,
    SpotRecheck,
    screen_offers,
)
from services.marketplace.market import (  # noqa: E402
    MarketNotFound,
    OfferPrice,
    QuoteDrop,
    market_view,
    offer_price_in_view,
    quote_in_view,
)
from services.marketplace.models import (  # noqa: E402
    SPOT_TICK_KEEP,
    CatalogModel,
    FulfillmentMode,
    Listing,
    Offer,
    OnStale,
    Provider,
    ServiceTier,
    SpotCurrent,
    SpotMode,
    SpotPolicy,
    SpotTick,
)
from services.marketplace.observability import SpotLockResult  # noqa: E402
from services.marketplace.price_locks import (  # noqa: E402
    PriceLockInvalid,
    lock_lines,
    locked_ask,
)
from services.marketplace.spot import (  # noqa: E402
    POLICY_MIN_INTERVAL,
    SCHEDULED,
    SPOT_NS,
    SPOT_PUSH_RPM,
    PostedTick,
    SpotConflict,
    SpotPolicySpec,
    SpotRefused,
    SpotTooSoon,
    admit_push,
    end_spot_policy,
    lift_spot_suspension,
    post_tick,
    post_tick_held,
    set_spot_policy,
    suspend_spot,
)
from services.marketplace.spot_ask import (  # noqa: E402
    SPOT_BOARD_CAPACITY,
    SpotAsk,
    board_size,
    fresh_states,
    hold_states,
    load_states,
    spot_states,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")

HEAVY = "meta-llama/llama-3.1-405b"
LLAMA = "meta-llama/llama-3.1-70b"
REASONER = "deepseek/deepseek-r1"
SPEECH = "hexgrad/kokoro-82m"
DURATION = "request_duration"
RACE = "tokens_in"
MINUTE = timedelta(minutes=1)
NOTICE = timedelta(minutes=5)


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def _policy(
    metrics: tuple[str, ...],
    floor: str,
    ceiling: str,
    *,
    on_stale: OnStale = OnStale.BASE,
    notice: timedelta = NOTICE,
    mode: SpotMode = SpotMode.PUSH,
) -> SpotPolicySpec:
    return SpotPolicySpec(
        metrics=metrics,
        floor={m: Decimal(floor) for m in metrics},
        ceiling={m: Decimal(ceiling) for m in metrics},
        max_step_bps=2000,
        min_interval=MINUTE,
        default_ttl=timedelta(minutes=30),
        lock_ttl=timedelta(seconds=60),
        increase_notice=notice,
        on_stale=on_stale,
        mode=mode,
    )


async def _offer(db: Database, slug: str, provider: Provider) -> Offer:
    model = await CatalogModel.objects.using(db).filter(slug=slug).first()
    listing = (
        await Listing.objects.using(db)
        .filter(model_id=model.id, provider_id=provider.id)
        .first()
    )
    return (
        await Offer.objects.using(db)
        .filter(listing_id=listing.id, valid_until__isnull=True)
        .order_by("id")
        .first()
    )


async def _post_at(
    db: Database,
    offer_id: int,
    at: datetime,
    price: str,
    key: str,
    *,
    ttl: timedelta | None = None,
) -> PostedTick:
    """Post ``price`` for the heavy offer's one metric as if the database's
    clock read ``at`` at the lock."""
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer_id)
        return await post_tick_held(
            offer_id,
            {DURATION: Decimal(price)},
            provider_prices=None,
            ttl=ttl,
            source=SpotMode.PUSH,
            key=key,
            by=None,
            now=at,
            db=db,
        )


async def _refused[E: Exception, T](kind: type[E], attempt: Awaitable[T]) -> E | None:
    try:
        await attempt
    except kind as exc:
        return exc
    return None


def _rule(ticks: list[SpotTick], at: datetime) -> int | None:
    """The spec's rule from the rows: the highest seq taken effect by ``at``,
    none if it has expired then."""
    live = [t for t in ticks if t.effective_at <= at]
    if not live:
        return None
    top = max(live, key=lambda t: t.seq)
    return None if at >= top.expires_at else top.seq


def _seq(ask: SpotAsk | None) -> int | None:
    return None if ask is None else ask.prices.seq


# ── The policy and the verb's invariants ─────────────────────────────────────


async def policy_and_posts(db: Database, globex: Provider, acme: Provider) -> None:
    print("\n== a spot policy on globex's heavy offer ==")
    heavy = await _offer(db, HEAVY, globex)
    wrong_metric = await _refused(
        SpotRefused,
        set_spot_policy(
            globex, heavy.id, _policy(("tokens_in",), "0", "1"), by=None, db=db
        ),
    )
    check(
        "a metric the offer's card does not price for the customer is refused by name",
        wrong_metric is not None and "tokens_in" in str(wrong_metric),
        str(wrong_metric),
    )
    inverted = await _refused(
        SpotRefused,
        set_spot_policy(
            globex, heavy.id, _policy((DURATION,), "0.002", "0.001"), by=None, db=db
        ),
    )
    check("a floor above its ceiling is refused", inverted is not None)
    scheduled = await _refused(
        SpotRefused,
        set_spot_policy(
            globex,
            heavy.id,
            _policy((DURATION,), "0", "1", mode=SpotMode.SCHEDULE),
            by=None,
            db=db,
        ),
    )
    check("a mode not offered yet is refused by name", scheduled is not None)
    foreign = await _refused(
        MarketNotFound,
        set_spot_policy(acme, heavy.id, _policy((DURATION,), "0", "1"), by=None, db=db),
    )
    check(
        "another provider's offer is 404, as one that does not exist",
        foreign is not None,
    )
    policy = await set_spot_policy(
        globex, heavy.id, _policy((DURATION,), "0.0005", "0.0030"), by=None, db=db
    )
    check(
        "the policy is set, in the currency of the offer's cards",
        policy.currency == "USD" and policy.metrics == [DURATION],
        str(policy.currency),
    )

    print("\n== posts at stated instants ==")
    t1 = policy.valid_from + MINUTE
    first = await _post_at(db, heavy.id, t1, "0.0010", "k1")
    tick1 = first.tick
    check(
        "the first ask takes effect at once, seq 1",
        tick1.seq == 1 and tick1.effective_at == t1 and not first.replayed,
        f"{tick1.seq} {tick1.effective_at}",
    )
    soon = await _refused(
        SpotTooSoon, _post_at(db, heavy.id, t1 + timedelta(seconds=30), "0.0011", "k2")
    )
    check(
        "a post 30 s later is 429 inside min_interval, Retry-After 30 (I4)",
        soon is not None
        and soon.status_code == 429
        and soon.headers.get("retry-after") == "30",
        "" if soon is None else str(soon.headers),
    )
    t2 = t1 + 2 * MINUTE
    stepped = await _refused(SpotRefused, _post_at(db, heavy.id, t2, "0.0013", "k3"))
    check(
        "a 30 % move past max_step_bps 2000 is refused, never clamped (I3)",
        stepped is not None and "2000" in str(stepped),
        str(stepped),
    )
    high = await _refused(SpotRefused, _post_at(db, heavy.id, t2, "0.0031", "k4"))
    low = await _refused(SpotRefused, _post_at(db, heavy.id, t2, "0.0004", "k5"))
    check(
        "an ask above the ceiling or below the floor is refused (I2)",
        high is not None
        and "ceiling" in str(high)
        and low is not None
        and "floor" in str(low),
        f"{high} / {low}",
    )
    lifetime = await _refused(
        SpotRefused,
        _post_at(db, heavy.id, t2, "0.0010", "k6", ttl=timedelta(hours=25)),
    )
    check("a TTL past 24 h is refused (I7)", lifetime is not None)
    up = (await _post_at(db, heavy.id, t2, "0.0011", "k7")).tick
    check(
        "a 10 % increase is announced: effective increase_notice (5 min) after "
        "it is published, seq 2 (I5)",
        up.seq == 2 and up.published_at == t2 and up.effective_at == t2 + NOTICE,
        f"{up.seq} {up.effective_at}",
    )
    t3 = t2 + 2 * MINUTE
    up2 = (await _post_at(db, heavy.id, t3, "0.0012", "k8")).tick
    current = await SpotCurrent.objects.using(db).filter(offer_id=heavy.id).first()
    check(
        "a second increase is measured from the first (the latest ask) and "
        "queues behind it; the current tick is still seq 1",
        up2.seq == 3
        and up2.effective_at == t3 + NOTICE
        and current is not None
        and current.seq == 1
        and current.pending_tick_ids == [up.id, up2.id]
        and current.last_seq == 3,
        "" if current is None else f"{current.seq} {current.pending_tick_ids}",
    )
    queued = (await load_states([heavy.id], {heavy.id: 1}, db))[heavy.id]
    check(
        "the queued increases come into force each at its own instant: seq 1 "
        "until t2 + 5 min, seq 2 until t3 + 5 min, then seq 3",
        _seq(queued.ask_at(t2 + NOTICE - timedelta(seconds=1))) == 1
        and _seq(queued.ask_at(t2 + NOTICE)) == 2
        and _seq(queued.ask_at(t3 + NOTICE)) == 3,
    )
    t4 = t3 + 2 * MINUTE  # t2 + 4 min: the first increase is not yet in force
    too_far = await _refused(SpotRefused, _post_at(db, heavy.id, t4, "0.0009", "k9"))
    check(
        "a decrease is measured from the latest ask too: 0.0012 → 0.0009 is "
        "25 %, past the step",
        too_far is not None,
    )
    down = (await _post_at(db, heavy.id, t4, "0.0010", "k10")).tick
    current = await SpotCurrent.objects.using(db).filter(offer_id=heavy.id).first()
    check(
        "a decrease takes effect at once and supersedes every announced "
        "increase: current seq 4, nothing pending",
        down.seq == 4
        and down.effective_at == t4
        and current is not None
        and current.seq == 4
        and current.pending_tick_ids == [],
        "" if current is None else f"{current.seq} {current.pending_tick_ids}",
    )
    replay = await _post_at(db, heavy.id, t4 + 3 * MINUTE, "0.00100", "k10")
    check(
        "a retry of a key with the same prices (0.00100 = 0.0010) answers the "
        "stored tick: replayed, no new row",
        replay.replayed and replay.tick.id == down.id,
        f"{replay.replayed} {replay.tick.id}",
    )
    reused = await _refused(
        SpotConflict, _post_at(db, heavy.id, t4 + 3 * MINUTE, "0.0011", "k10")
    )
    check("the same key with other prices is 409", reused is not None)

    print("\n== the ask a state answers equals the rule over the rows ==")
    ticks = list(
        await SpotTick.objects.using(db).filter(offer_id=heavy.id).order_by("seq").all()
    )
    state = (await load_states([heavy.id], {heavy.id: 1}, db))[heavy.id]
    instants = [t1 + timedelta(seconds=s) for s in range(0, 40 * 60, 17)]
    mismatched = [
        at
        for at in instants
        if at >= state.current.prices.effective_at
        and _seq(state.ask_at(at)) != _rule(ticks, at)
    ]
    check(
        "at every instant after the current tick took effect, the state's ask "
        "is the rule's (highest seq taken effect, unless expired)",
        mismatched == [] and len(ticks) == 4,
        f"{mismatched[:3]} ticks {len(ticks)}",
    )
    check(
        "the rule itself: seq 1 until the decrease (t2 + 4 min), seq 4 from "
        "then — the announced increases (effective t2 + 5 min, t3 + 5 min) "
        "never come into force",
        _rule(ticks, t4 - timedelta(seconds=1)) == 1
        and _rule(ticks, t4) == 4
        and _rule(ticks, t2 + NOTICE) == 4
        and _rule(ticks, t3 + NOTICE) == 4,
    )

    print("\n== the table holds I1 and I7 for any writer ==")
    dup = await _refused(
        Exception,
        db.execute(
            "INSERT INTO mkt_spot_ticks (offer_id, policy_id, seq, published_at, "
            "effective_at, expires_at, prices, provider_prices, source, "
            "idempotency_key, created_at, updated_at) VALUES ($1, $2, 1, $3, $3, "
            "$4, '{}'::jsonb, '{}'::jsonb, 'push', 'raw-dup', now(), now())",
            heavy.id,
            policy.id,
            t1,
            t1 + MINUTE,
        ),
    )
    check("a second tick with a seq already used is refused (I1)", dup is not None)
    long = await _refused(
        Exception,
        db.execute(
            "INSERT INTO mkt_spot_ticks (offer_id, policy_id, seq, published_at, "
            "effective_at, expires_at, prices, provider_prices, source, "
            "idempotency_key, created_at, updated_at) VALUES ($1, $2, 99, $3, $3, "
            "$4, '{}'::jsonb, '{}'::jsonb, 'push', 'raw-long', now(), now())",
            heavy.id,
            policy.id,
            t1,
            t1 + timedelta(hours=24, seconds=1),
        ),
    )
    check("a tick living past 24 h is refused by the table (I7)", long is not None)


# ── Concurrent posters ───────────────────────────────────────────────────────


@dataclass(slots=True)
class _Race:
    """The shared state of the concurrency property: its loop, pool, offer
    and the instant the next post is stated at (advanced under the lock)."""

    loop: asyncio.AbstractEventLoop
    db: Database
    offer_id: int
    next_at: datetime
    keys: int = 0


async def _race_post(race: _Race, price: Decimal) -> bool:
    race.keys += 1
    key = f"race-{race.keys}"
    async with race.db.transaction():
        await locked_key(race.db, SPOT_NS, race.offer_id)
        # The instant is read under the lock, as the verb's spot_now is.
        at = race.next_at
        race.next_at = at + MINUTE
        try:
            await post_tick_held(
                race.offer_id,
                {RACE: price},
                provider_prices=None,
                ttl=None,
                source=SpotMode.PUSH,
                key=key,
                by=None,
                now=at,
                db=race.db,
            )
        except SpotRefused:
            return False
    return True


async def _race_round(race: _Race, prices: list[Decimal]) -> None:
    await asyncio.gather(*(_race_post(race, p) for p in prices))
    seqs = [
        t.seq
        for t in await SpotTick.objects.using(race.db)
        .filter(offer_id=race.offer_id)
        .order_by("seq")
        .all()
    ]
    current = (
        await SpotCurrent.objects.using(race.db).filter(offer_id=race.offer_id).first()
    )
    check(
        f"{len(prices)} concurrent posters: seqs gapless from 1, last_seq = count",
        seqs == list(range(1, len(seqs) + 1))
        and current is not None
        and current.last_seq == len(seqs),
        f"{seqs[-5:]} {None if current is None else current.last_seq}",
    )


def race_property(race: _Race) -> None:
    prices = st.lists(
        st.sampled_from([Decimal("3.00"), Decimal("3.10"), Decimal("2.90")]),
        min_size=2,
        max_size=6,
    )

    @given(prices)
    @settings(max_examples=8, deadline=None, database=None)
    def seq_gapless(batch: list[Decimal]) -> None:
        race.loop.run_until_complete(_race_round(race, batch))

    seq_gapless()


# ── The quote path ───────────────────────────────────────────────────────────


async def quote_path(db: Database, globex: Provider, acme: Provider) -> None:
    print("\n== the ask on a quote ==")
    llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    tier = await ServiceTier.objects.using(db).filter(code="standard").first()
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    ours = await _offer(db, LLAMA, globex)
    theirs = await _offer(db, LLAMA, acme)

    async def quote() -> dict[int, tuple[Decimal, int | None]]:
        view = await market_view(
            llama,
            mode,
            tier,
            utc_now(),
            customer_org_id=umbrella.id,
            currency="USD",
            db=db,
        )
        got = quote_in_view(
            view, tokens_in=1_000_000, tokens_out=1_000_000, attributes={}
        )
        return {
            line.offer_id: (
                line.cost.amount,
                None if line.ask is None else line.ask.prices.seq,
            )
            for line in got.lines
        }

    before = await quote()
    check(
        "with no spot policy anywhere the quote is the cards' (globex 0.70 + "
        "0.95 per million)",
        before.get(ours.id) == (Decimal("1.65"), None),
        str(before),
    )
    await set_spot_policy(
        globex,
        ours.id,
        _policy(("tokens_in", "tokens_out"), "0.10", "5.00", notice=timedelta(0)),
        by=None,
        db=db,
    )
    base = await quote()
    check(
        "a policy with no tick yet and on_stale = base sells at the card",
        base.get(ours.id) == (Decimal("1.65"), None),
        str(base),
    )
    await post_tick(
        ours.id,
        {"tokens_in": Decimal("0.60"), "tokens_out": Decimal("0.80")},
        provider_prices=None,
        ttl=None,
        source=SpotMode.PUSH,
        key="q1",
        by=None,
        db=db,
    )
    after = await quote()
    check(
        "the posting thread reads its tick at once: the line is priced at the "
        "ask exactly (0.60 + 0.80 = 1.40 per million each) and names seq 1; "
        "acme's offer keeps its card",
        after.get(ours.id) == (Decimal("1.40"), 1)
        # acme's line priced at its own card, no ask — compared within one
        # quote: its cards are time-of-week (NY peak / off-peak), so the
        # amount of two quotes at two wall instants may differ.
        and theirs.id in after
        and after[theirs.id][1] is None,
        str(after),
    )
    states = await spot_states([ours.id, theirs.id], utc_now(), db)
    check(
        "the board holds a state for the spot offer only",
        set(states) == {ours.id},
        str(set(states)),
    )
    await set_spot_policy(
        acme,
        theirs.id,
        _policy(
            ("tokens_in", "tokens_out"), "0.10", "5.00", on_stale=OnStale.UNROUTABLE
        ),
        by=None,
        db=db,
    )
    view = await market_view(
        llama,
        mode,
        tier,
        utc_now(),
        customer_org_id=umbrella.id,
        currency="USD",
        db=db,
    )
    stale = quote_in_view(view, tokens_in=1000, tokens_out=100, attributes={})
    check(
        "on_stale = unroutable with no tick drops acme's offer (spot_stale); "
        "globex's is still sold at its ask",
        (theirs.id, QuoteDrop.SPOT_STALE) in stale.dropped
        and any(line.offer_id == ours.id for line in stale.lines),
        str(stale.dropped),
    )
    order = RequestOrder(
        model=LLAMA,
        mode="realtime",
        tier="standard",
        tokens_in=1_000_000,
        max_tokens_out=1_000_000,
    )
    screened = await screen_offers(
        order,
        llama,
        mode,
        tier,
        utc_now(),
        org_id=umbrella.id,
        app_id=None,
        key_id=None,
        db=db,
    )
    line = next(line for line in screened.lines if line.offer_id == ours.id)
    locks = await lock_lines([line], org_id=umbrella.id, key_id=None, db=db)
    check(
        "a lock is issued on the ask the tables still hold in force",
        ours.id in locks and locks[ours.id].tick_id == line.ask.prices.tick_id,
        str(locks),
    )
    # Another process ends the policy: this thread's board, held as it was
    # (as a board a second stale reads), still prices the line at the ask.
    held = await spot_states([ours.id], utc_now(), db)
    await end_spot_policy(globex, ours.id, by=None, reason="test", db=db)
    hold_states(db, [ours.id], held, monotonic() + 3600)
    stale_board = await quote()
    async with db.transaction():
        admitted = await SpotRecheck(screened, order).line(line, db)
    refused = await _refused(
        PriceLockInvalid,
        locked_ask(locks[ours.id].token, org_id=umbrella.id, key_id=None, db=db),
    )
    no_lock = await lock_lines([line], org_id=umbrella.id, key_id=None, db=db)
    check(
        "the board still says 1.40, but admission reads the tables now: the "
        "line is priced at the card (1.65), no ask; the "
        "lock quoted under the ended policy is refused (offer) and none is "
        "issued on the stale ask",
        stale_board.get(ours.id) == (Decimal("1.40"), 1)
        and admitted.ask is None
        and admitted.cost.amount == Decimal("1.65")
        and admitted.net is not None
        and refused is not None
        and refused.reason is SpotLockResult.OFFER
        and no_lock == {},
        f"{stale_board.get(ours.id)} {admitted.cost.amount} {refused} {no_lock}",
    )
    hold_states(db, [ours.id], {}, 0.0)
    ended = await quote()
    check(
        "a policy ended: the offer sells at its card again (the tick, posted "
        "under the ended policy, no longer applies)",
        ended.get(ours.id) == (Decimal("1.65"), None),
        str(ended),
    )
    # Offer ids pile up on a thread's board (every republish is a new offer):
    # past its capacity the board is emptied, generations and states alike,
    # and the next ask reads the named offers outright.
    gone = range(10**8, 10**8 + SPOT_BOARD_CAPACITY)
    hold_states(db, gone, {}, monotonic() + 3600)
    full = board_size(db)
    await spot_states([ours.id, theirs.id], utc_now(), db)
    emptied = board_size(db)
    hold_states(db, [ours.id, theirs.id], {}, 0.0)
    check(
        "a board past its capacity is emptied — its offer generations too — "
        "and answers the next ask from the offers it names",
        full.generations > SPOT_BOARD_CAPACITY
        and emptied.generations == 2
        and emptied.states <= 2,
        f"{full} → {emptied}",
    )


async def policy_changes(db: Database, acme: Provider) -> None:
    print("\n== a policy change under notice (I5 across a change) ==")
    reasoner = await _offer(db, REASONER, acme)
    metric = "content_tokens_out"

    def spec(notice: timedelta, step: int, ceiling: str = "5.00") -> SpotPolicySpec:
        return SpotPolicySpec(
            metrics=(metric,),
            floor={metric: Decimal("1.00")},
            ceiling={metric: Decimal(ceiling)},
            max_step_bps=step,
            min_interval=MINUTE,
            default_ttl=timedelta(hours=2),
            lock_ttl=timedelta(seconds=60),
            increase_notice=notice,
        )

    with override_setting(POLICY_MIN_INTERVAL, 3600):
        held = await set_spot_policy(
            acme, reasoner.id, spec(timedelta(hours=1), 2000), by=None, db=db
        )
        throttled = await _refused(
            SpotTooSoon,
            set_spot_policy(
                acme, reasoner.id, spec(timedelta(0), 5000), by=None, db=db
            ),
        )
    check(
        "a second policy change of one offer inside the setting's interval is "
        "429 with Retry-After",
        throttled is not None and "retry-after" in throttled.headers,
        "" if throttled is None else str(throttled.detail),
    )
    await post_tick(
        reasoner.id,
        {metric: Decimal("2.00")},
        provider_prices=None,
        ttl=None,
        source=SpotMode.PUSH,
        key="notice-1",
        by=None,
        db=db,
    )
    before = utc_now()
    later = await set_spot_policy(
        acme, reasoner.id, spec(timedelta(0), 5000), by=None, db=db
    )
    after = utc_now()
    ended = await SpotPolicy.objects.using(db).filter(id=held.id).first()
    state = (await load_states([reasoner.id], {reasoner.id: 1}, db))[reasoner.id]
    check(
        "a replacement that could sell above the ask in force (its card, 2.19, "
        "over the 2.00 ask) begins only after the held policy's notice (1 h): "
        "the held policy keeps the offer at its ask until then",
        before + timedelta(hours=1) <= later.valid_from <= after + timedelta(hours=1)
        and ended is not None
        and ended.valid_until == later.valid_from
        and ended.reason.startswith(SCHEDULED)
        and ended.ended_at is None
        and state.ask_at(after) is not None
        and state.ask_at(after).prices.customer(metric) == Decimal("2.00"),
        f"{later.valid_from} {None if ended is None else ended.reason}",
    )
    again = await _refused(
        SpotConflict,
        end_spot_policy(acme, reasoner.id, by=None, reason="again", db=db),
    )
    check(
        "while a change is set to take effect, another is refused by name (409)",
        again is not None and "already changing" in str(again),
        str(again),
    )
    suspended = await suspend_spot(reasoner.id, "reviewing a change", by=None, db=db)
    cancelled = await SpotPolicy.objects.using(db).filter(id=later.id).first()
    check(
        "an operator's suspension cuts the held policy now and cancels the "
        "change set for later (an empty interval, kept as the record)",
        suspended.suspended is not None
        and suspended.suspended.valid_until is None
        and cancelled is not None
        and cancelled.valid_until == cancelled.valid_from
        and cancelled.ended_at is not None,
        "" if cancelled is None else f"{cancelled.valid_from} {cancelled.valid_until}",
    )
    await lift_spot_suspension(reasoner.id, by=None, db=db)
    fresh = await set_spot_policy(
        acme, reasoner.id, spec(timedelta(0), 5000), by=None, db=db
    )
    check(
        "after the suspension, a policy that cannot sell above what the offer "
        "sells at now (its card) begins at once",
        fresh.valid_from <= utc_now(),
        str(fresh.valid_from),
    )
    at = utc_now() + 2 * MINUTE
    stepped = await _refused(
        SpotRefused,
        _post_metric(db, reasoner.id, metric, at, "4.00", "notice-2"),
    )
    check(
        "the step is measured across the change: 2.00 (the last ask, under the "
        "old policy) → 4.00 is past the new policy's 50 %",
        stepped is not None and "5000" in str(stepped),
        str(stepped),
    )
    raised = (await _post_metric(db, reasoner.id, metric, at, "3.00", "notice-3")).tick
    check(
        "an increase under the new policy (notice 0) still owes the old "
        "policy's notice (1 h) until it runs out since the old one ended",
        raised.effective_at == at + timedelta(hours=1),
        f"{raised.published_at} → {raised.effective_at}",
    )


async def _post_metric(
    db: Database, offer_id: int, metric: str, at: datetime, price: str, key: str
) -> PostedTick:
    async with db.transaction():
        await locked_key(db, SPOT_NS, offer_id)
        return await post_tick_held(
            offer_id,
            {metric: Decimal(price)},
            provider_prices=None,
            ttl=None,
            source=SpotMode.PUSH,
            key=key,
            by=None,
            now=at,
            db=db,
        )


async def push_rate(globex: Provider) -> None:
    print("\n== the organization's push rate ==")
    for _ in range(SPOT_PUSH_RPM):
        await admit_push(globex)
    over = await _refused(SpotTooSoon, admit_push(globex))
    check(
        f"past {SPOT_PUSH_RPM} pushes a minute the next is 429 with Retry-After",
        over is not None and "retry-after" in over.headers,
        "" if over is None else str(over.headers),
    )


async def retention(db: Database) -> None:
    print("\n== retention ==")
    rules = retained_models().get("mkt_spot_ticks", ())
    check(
        "ticks are swept 90 days after they expire (retention on expires_at)",
        len(rules) == 1
        and rules[0].field == "expires_at"
        and rules[0].expiry
        and rules[0].keep == SPOT_TICK_KEEP == timedelta(days=90),
        str(rules),
    )
    before = await SpotTick.objects.using(db).count()
    swept = await expire(SpotTick, db=db)
    check(
        "the sweep runs on the tick table (its writers name the sweeper) and "
        "removes no tick still within its window",
        swept == 0 and await SpotTick.objects.using(db).count() == before > 0,
        f"swept {swept} of {before}",
    )


async def one_clock(db: Database, acme: Provider) -> None:
    """Spot is written and judged on one clock, the platform's, and per
    offer it never goes back.

    Spot used to stamp policies and ticks with the database's clock at the
    spot lock while a quote judged them at its platform instant: with the
    platform's clock a day ahead, the ask posted "now" had expired by the
    quote's instant and the policy had not begun. And with app hosts whose
    clocks differ, a host a day behind posted "before" the last post (429 for
    a day) and found no policy in force to end. The process clock is moved
    between writes, as each host reads its own."""
    print("\n== one clock: spot under a moved clock and skewed hosts ==")
    speech = await CatalogModel.objects.using(db).filter(slug=SPEECH).first()
    mode = await FulfillmentMode.objects.using(db).filter(code="realtime").first()
    tier = await ServiceTier.objects.using(db).filter(code="standard").first()
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    offer = await _offer(db, SPEECH, acme)
    metric = "characters_in"
    skew = timedelta(days=1)
    with shifted_wall_clock() as clock:
        clock.advance(skew)  # host A: a day ahead of the database
        before = utc_now()
        policy = await set_spot_policy(
            acme, offer.id, _policy((metric,), "0.010", "0.030"), by=None, db=db
        )
        posted = await post_tick(
            offer.id,
            {metric: Decimal("0.012")},
            provider_prices=None,
            ttl=None,
            source=SpotMode.PUSH,
            key="clock-1",
            by=None,
            db=db,
        )
        after = utc_now()
        view = await market_view(
            speech, mode, tier, utc_now(), customer_org_id=umbrella.id, currency="USD"
        )
        priced = offer_price_in_view(view, offer.id)
        fresh = await fresh_states([offer.id], db)
        check(
            "a day ahead of the database, the policy and the post are stamped "
            "on the platform's clock, and the quote and the fresh read price "
            "the offer at that ask",
            before <= policy.valid_from <= posted.tick.published_at <= after
            and isinstance(priced, OfferPrice)
            and priced.ask is not None
            and priced.ask.prices.tick_id == posted.tick.id
            and fresh.ask(offer.id) is not None
            and fresh.ask(offer.id).prices.tick_id == posted.tick.id,
            f"{policy.valid_from} {posted.tick.published_at} {priced}",
        )
        clock.step_back(skew)  # host B: on the database's clock, a day behind A
        lagging = await _refused(
            SpotTooSoon,
            post_tick(
                offer.id,
                {metric: Decimal("0.011")},
                provider_prices=None,
                ttl=None,
                source=SpotMode.PUSH,
                key="clock-2",
                by=None,
                db=db,
            ),
        )
        ended = await end_spot_policy(acme, offer.id, by=None, reason="B", db=db)
    check(
        "the lagging host's post is measured from the last post in lock order "
        "-- 429 for the policy's min_interval (60 s), not its day of skew -- "
        "and its end finds the policy A set and ends it after the notice from "
        "the offer's latest instant",
        lagging is not None
        and lagging.retry == int(MINUTE.total_seconds())
        and ended is not None
        and ended.id == policy.id
        and ended.valid_until == posted.tick.published_at + NOTICE,
        f"retry {None if lagging is None else lagging.retry}; "
        f"ended {None if ended is None else ended.valid_until}",
    )


async def _providers(db: Database) -> tuple[Provider, Provider]:
    globex = await Provider.objects.using(db).filter(slug="globex").first()
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    return globex, acme


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=8)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        _tours(loop, db)
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


def _tours(loop: asyncio.AbstractEventLoop, db: Database) -> None:
    # The tours replace policies within minutes; the per-offer rate limit
    # of policy changes is proved on its own (policy_changes).
    with override_setting(POLICY_MIN_INTERVAL, 0):
        globex, acme = loop.run_until_complete(_providers(db))
        loop.run_until_complete(policy_and_posts(db, globex, acme))
        loop.run_until_complete(policy_changes(db, acme))
        print("\n== concurrent posters (Hypothesis) ==")
        mistral = loop.run_until_complete(_offer(db, "mistralai/mistral-large", globex))
        loop.run_until_complete(
            set_spot_policy(
                globex, mistral.id, _policy((RACE,), "1.00", "9.00"), by=None, db=db
            )
        )
        race = _Race(loop, db, mistral.id, utc_now() + MINUTE)
        race_property(race)
        loop.run_until_complete(quote_path(db, globex, acme))
        loop.run_until_complete(push_rate(globex))
        loop.run_until_complete(retention(db))
        loop.run_until_complete(one_clock(db, acme))


if __name__ == "__main__":
    run_main(main)
