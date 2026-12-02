"""The spot ask a sale is priced at — read on the quote path, frozen on the
snapshot, overlaid by the rater.

A spot offer's price is a series of posted ticks
(:class:`~services.marketplace.models.SpotTick`, written only by
:mod:`services.marketplace.spot`); "the ask in force at t" is the tick of
highest ``seq`` whose ``effective_at`` ≤ t, unless it has expired, under the
offer's policy in force at t. This module is the READ side, and a leaf: it
depends on the models and the platform only, so the market's quote path and
the rater can read it without importing the verbs.

**The hot path reads no table per request.** Each request thread keeps its
own board (:class:`_Board`, in a native thread slot — scaling rule 2): per
offer, the policy spans, the current tick and an announced increase, each
stamped with the offer's key generation (:data:`SPOT_WATCH`, a
:class:`~hyperdjango.generations.KeyedGenerationWatch` the post verb raises
in its transaction). A thread re-reads, at most every
:data:`SPOT_RECHECK_SECONDS`, the keys raised since the counter value it last
saw — one statement — and reloads only the offers whose generation moved.
Between rechecks an ask is decided in memory: expiry and a noticed increase
coming into force are pure functions of the instant asked about.

Why per thread and not one pinned process table: a tick replaces its
offer's value every few minutes, and a pinned value is never freed (the
immortal rule 2 — a replaced entry is a leak that grows with traffic), while
an unpinned value in a shared table is a contended reference count on every
read. A thread-owned value is neither. The watch's own process table is not
used either (its values are pinned per raise): the board reads
:meth:`~hyperdjango.generations.KeyedGenerationWatch.changed_since` and keeps
the counter itself.

The staleness bound is :data:`SPOT_RECHECK_SECONDS` for a tick posted in
another process or thread; the posting thread drops its own entry at COMMIT
(:func:`note_posted`), so it reads its post at once; and a thread rechecks
before its interval runs out when a sibling has already read further
(:meth:`~hyperdjango.generations.KeyedGenerationWatch.observed_in`), so an
ask never goes backwards across the process's threads. The board serves quotes
and explain only: the reads that freeze money — an accept's admission, a
batch submission, a fallback and a price lock's issue — read the chosen
offer's state from the tables now (:func:`fresh_states`), never a board.

**One clock.** Every spot instant — a policy's span, a tick's
``published_at``/``effective_at``/``expires_at``, a price lock's expiry — is
written on the platform's clock (:func:`~services.marketplace.spot.spot_now`,
read under the offer's spot lock) and judged on it: a quote at its instant,
an accept and a price lock at :func:`fresh_states`' ``utc_now()``.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from time import monotonic

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.expressions import Q
from hyperdjango.generations import KeyedGenerationWatch, database_tag
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.threadstate import read_thread_slot, thread_slot, write_thread_slot
from hyperdjango.types import JSONValue
from services.marketplace.models import (
    OnStale,
    RequestSnapshot,
    SpotCurrent,
    SpotPolicy,
    SpotTick,
)

SPOT_RECHECK_SECONDS = 1.0
"""How long a thread answers from its board before it asks which offers'
spot state moved — the bound on how stale an ask read in another process
may be."""

SPOT_BOARD_CAPACITY = 16384
"""Offers one thread's board keeps — their generations and their states. Past
it the board is emptied and refilled from what is asked next (an offer
replaced leaves its id behind; this bounds the ids left behind, never a
wrong answer: an emptied board reads the named offers' generations
outright). It starts over BEFORE an ask that would not fit, rather than
evicting one entry at a time, because an absent offer reads as "no spot
state": no entry may leave between an ask's reads and its lookups."""

SPOT_HISTORY = immortal(timedelta(hours=1))
"""How far before its load a board state answers: policies that ended
earlier are not kept, and an instant before that (or before the current
tick took effect) is read from the tables (:func:`_states_at`)."""

SPOT_WATCH = KeyedGenerationWatch("mkt-spot", recheck_seconds=SPOT_RECHECK_SECONDS)
"""Raised per offer by every write of its spot policy or ticks, in the
writing transaction (``adopt=False``: nothing reads the watch's table)."""

_BOARD_SLOT = thread_slot("marketplace.spot_board")


@dataclass(frozen=True, slots=True)
class SpotPrices:
    """The prices of one tick, as a sale freezes them and the rater overlays
    them on the card: the customer's ask and — under a spread contract —
    the provider's, metric → exact amount (sorted by metric), per the unit
    and ``per`` of the card's price of that metric."""

    tick_id: int
    seq: int
    effective_at: datetime
    prices: tuple[tuple[str, Decimal], ...]
    provider_prices: tuple[tuple[str, Decimal], ...] = ()

    def customer(self, metric: str) -> Decimal | None:
        for code, amount in self.prices:
            if code == metric:
                return amount
        return None

    def provider(self, metric: str) -> Decimal | None:
        for code, amount in self.provider_prices:
            if code == metric:
                return amount
        return None

    def prices_json(self) -> dict[str, str]:
        return {code: str(amount) for code, amount in self.prices}

    def provider_prices_json(self) -> dict[str, str]:
        return {code: str(amount) for code, amount in self.provider_prices}

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "tick_id": self.tick_id,
            "seq": self.seq,
            "effective_at": self.effective_at.isoformat(),
            "prices": dict(self.prices_json()),
        }


def spot_spread_shortfalls(spot: SpotPrices) -> list[str]:
    """Why a sale at ``spot`` could not be rated under spread pricing (no
    take): a metric the ask prices with no provider price beside it, or one
    whose provider price is above the customer's (the provider would be
    owed more than the customer pays) — I6. Checked at post, at a contract's
    signing and again at sale (a customer rider may set no take where the
    listing's terms did)."""
    found: list[str] = []
    for metric, amount in spot.prices:
        owed = spot.provider(metric)
        if owed is None:
            found.append(f"spot tick #{spot.seq} states no provider price for {metric}")
        elif owed > amount:
            found.append(
                f"spot tick #{spot.seq} prices {metric} for the provider above "
                "the customer's ask"
            )
    return found


def decimal_pairs(stored: Mapping[str, str]) -> tuple[tuple[str, Decimal], ...]:
    """Stored decimal strings as exact amounts, sorted by metric."""
    return tuple((code, Decimal(stored[code])) for code in sorted(stored))


@dataclass(frozen=True, slots=True)
class SpotAsk:
    """A tick as the quote path reads it: its prices, the policy it was
    posted under, when it expires and when it was published — and the
    currency its prices are in (its policy's: the one currency of every card
    of the offer; empty when read without its policy, as the writer reads
    it)."""

    prices: SpotPrices
    policy_id: int
    expires_at: datetime
    published_at: datetime
    currency: str = ""


@dataclass(frozen=True, slots=True)
class SpotTerms:
    """What routing reads of one spot policy interval."""

    id: int
    valid_from: datetime
    valid_until: datetime | None
    on_stale: OnStale
    currency: str
    lock_ttl: timedelta = timedelta(0)
    """How long the provider honours a price lock quoted under this policy
    (:mod:`services.marketplace.price_locks`)."""

    def holds_at(self, at: datetime) -> bool:
        return self.valid_from <= at and (
            self.valid_until is None or at < self.valid_until
        )


@dataclass(frozen=True, slots=True)
class SpotState:
    """One offer's spot state as a board loaded it at generation
    ``generation`` (``-1``: read for one past instant, never kept): its
    policy spans, the tick that took effect last and the announced increases
    not yet in force then (in seq order). ``answers_from`` is the earliest
    instant it answers for — :data:`SPOT_HISTORY` before it was read (the
    policies that ended earlier were not kept); computed once when it is
    read, so a lookup allocates nothing."""

    generation: int
    answers_from: datetime
    policies: tuple[SpotTerms, ...]
    current: SpotAsk | None
    pending: tuple[SpotAsk, ...] = ()

    def policy_at(self, at: datetime) -> SpotTerms | None:
        """The spot policy in force at ``at`` (``None``: the offer has no
        spot price then)."""
        for terms in self.policies:
            if terms.holds_at(at):
                return terms
        return None

    def ask_at(self, at: datetime) -> SpotAsk | None:
        """The ask in force at ``at``: the latest tick taken effect by then
        (the announced increase once its instant has come), under the policy
        in force — ``None`` when there is none, it expired, or it was posted
        under another policy."""
        terms = self.policy_at(at)
        if terms is None:
            return None
        chosen = self.current
        for noticed in self.pending:
            if noticed.prices.effective_at <= at:
                chosen = noticed
        if (
            chosen is None
            or chosen.prices.effective_at > at
            or at >= chosen.expires_at
            or chosen.policy_id != terms.id
        ):
            return None
        return chosen

    def covers(self, at: datetime) -> bool:
        """Whether this state answers for ``at``: not before the policies it
        kept, nor before its current tick took effect."""
        if at < self.answers_from:
            return False
        return self.current is None or self.current.prices.effective_at <= at

    def unsold_at(self, at: datetime) -> bool:
        """Whether a sale at ``at`` is refused: no ask in force and the
        policy in force says a stale offer is not sold (``on_stale =
        unroutable``). With no ask and a ``base`` policy — or no policy —
        the offer sells at its card.

        The quote path's rule, with :meth:`ask_at`: the ask in force if
        there is one, else the policy's ``on_stale`` — two reads of this
        thread's own state and no allocation for an offer with none."""
        if self.ask_at(at) is not None:
            return False
        terms = self.policy_at(at)
        return terms is not None and terms.on_stale is OnStale.UNROUTABLE


def snapshot_prices(snapshot: RequestSnapshot) -> SpotPrices | None:
    """The spot prices ``snapshot`` froze (``None``: the card's own) — a pure
    function of the frozen row, so the rater reads no tick (I8)."""
    if snapshot.spot_tick_id is None:
        return None
    seq = snapshot.spot_seq
    effective_at = snapshot.spot_effective_at
    if seq is None or effective_at is None:
        raise ValueError(
            f"snapshot {snapshot.id}: a spot tick with no seq or instant frozen"
        )
    return SpotPrices(
        snapshot.spot_tick_id,
        seq,
        effective_at,
        decimal_pairs(snapshot.spot_prices),
        decimal_pairs(snapshot.spot_provider_prices),
    )


def spot_json(snapshot: RequestSnapshot) -> dict[str, JSONValue] | None:
    """The spot tick a snapshot froze, as its request's views show it:
    ``spot tick #seq at effective_at`` and the ask (``None``: sold at the
    card)."""
    prices = snapshot_prices(snapshot)
    if prices is None:
        return None
    return {
        **prices.to_json(),
        "provider_prices": dict(prices.provider_prices_json()),
    }


# ── Loading ──────────────────────────────────────────────────────────────────


NO_CURRENCIES: Mapping[int, str] = immortal({})


def tick_ask(tick: SpotTick, currency: str = "") -> SpotAsk:
    """A stored tick as an ask, its prices in ``currency`` (its policy's)."""
    return SpotAsk(
        SpotPrices(
            tick.id,
            tick.seq,
            tick.effective_at,
            decimal_pairs(tick.prices),
            decimal_pairs(tick.provider_prices),
        ),
        tick.policy_id,
        tick.expires_at,
        tick.published_at,
        currency,
    )


def current_ask(row: SpotCurrent, currency: str = "") -> SpotAsk:
    """The tick a :class:`SpotCurrent` row holds as current, as an ask."""
    return SpotAsk(
        SpotPrices(
            row.tick_id,
            row.seq,
            row.effective_at,
            decimal_pairs(row.prices),
            decimal_pairs(row.provider_prices),
        ),
        row.policy_id,
        row.expires_at,
        row.published_at,
        currency,
    )


def _terms(policy: SpotPolicy) -> SpotTerms:
    return SpotTerms(
        policy.id,
        policy.valid_from,
        policy.valid_until,
        policy.on_stale,
        policy.currency,
        policy.lock_ttl,
    )


async def _policies(
    offer_ids: Sequence[int], since: datetime, db: Database
) -> dict[int, list[SpotTerms]]:
    rows = (
        await SpotPolicy.objects.using(db)
        .filter(offer_id__in=list(offer_ids))
        .filter(Q(valid_until__isnull=True) | Q(valid_until__gt=since))
        .order_by("offer_id", "valid_from")
        .all()
    )
    found: dict[int, list[SpotTerms]] = {}
    for row in rows:
        found.setdefault(row.offer_id, []).append(_terms(row))
    return found


async def load_states(
    offer_ids: Sequence[int], generations: Mapping[int, int], db: Database
) -> dict[int, SpotState]:
    """The spot state of each offer as stored now, stamped with its
    generation in ``generations``: three reads for any number of offers."""
    since = utc_now() - SPOT_HISTORY
    policies = await _policies(offer_ids, since, db)
    currents = {
        row.offer_id: row
        for row in await SpotCurrent.objects.using(db)
        .filter(offer_id__in=list(offer_ids))
        .all()
    }
    currencies = {t.id: t.currency for held in policies.values() for t in held}
    pending = await pending_asks(currents.values(), db, currencies)
    states: dict[int, SpotState] = {}
    for offer_id in offer_ids:
        current = currents.get(offer_id)
        states[offer_id] = SpotState(
            generations.get(offer_id, 0),
            since,
            tuple(policies.get(offer_id, ())),
            None
            if current is None
            else current_ask(current, currencies.get(current.policy_id, "")),
            pending.get(offer_id, ()),
        )
    return states


@dataclass(frozen=True, slots=True)
class FreshStates:
    """The spot state of some offers read from the tables at one instant of
    the platform's clock (``at``) — never a board's: what the one read that
    freezes money decides on (an accept's admission, a price lock's issue).
    An offer with no spot policy has no state."""

    at: datetime
    states: Mapping[int, SpotState]

    def ask(self, offer_id: int) -> SpotAsk | None:
        state = self.states.get(offer_id)
        return None if state is None else state.ask_at(self.at)

    def terms(self, offer_id: int) -> SpotTerms | None:
        state = self.states.get(offer_id)
        return None if state is None else state.policy_at(self.at)


async def fresh_states(offer_ids: Sequence[int], db: Database) -> FreshStates:
    """The spot state of each of ``offer_ids`` as stored now, decided at the
    platform's clock — the one every spot instant is written on
    (:func:`~services.marketplace.spot.spot_now`) and a quote judges at; the
    board's staleness bound (:data:`SPOT_RECHECK_SECONDS`) does not apply.
    One read for offers with no spot policy (the policies), three with one."""
    at = utc_now()
    since = at - SPOT_HISTORY
    policies = await _policies(offer_ids, since, db)
    priced = [offer_id for offer_id in offer_ids if offer_id in policies]
    if not priced:
        return FreshStates(at, NO_STATES)
    currents = {
        row.offer_id: row
        for row in await SpotCurrent.objects.using(db).filter(offer_id__in=priced).all()
    }
    currencies = {t.id: t.currency for held in policies.values() for t in held}
    pending = await pending_asks(currents.values(), db, currencies)
    states: dict[int, SpotState] = {}
    for offer_id in priced:
        current = currents.get(offer_id)
        states[offer_id] = SpotState(
            -1,
            since,
            tuple(policies[offer_id]),
            None
            if current is None
            else current_ask(current, currencies.get(current.policy_id, "")),
            pending.get(offer_id, ()),
        )
    return FreshStates(at, states)


def same_ask(one: SpotAsk | None, other: SpotAsk | None) -> bool:
    """Whether two reads priced a line at the same ask (the same tick, or
    none)."""
    if one is None or other is None:
        return one is other
    return one.prices.tick_id == other.prices.tick_id


async def pending_asks(
    currents: Iterable[SpotCurrent],
    db: Database,
    currencies: Mapping[int, str] = NO_CURRENCIES,
) -> dict[int, tuple[SpotAsk, ...]]:
    """The announced increases each row names, as asks in seq order, by
    offer — one read; each in its policy's currency when ``currencies``
    (policy id → currency) names it."""
    wanted = [tick_id for row in currents for tick_id in row.pending_tick_ids]
    if not wanted:
        return {}
    found: dict[int, list[SpotAsk]] = {}
    for tick in (
        await SpotTick.objects.using(db).filter(id__in=wanted).order_by("seq").all()
    ):
        found.setdefault(tick.offer_id, []).append(
            tick_ask(tick, currencies.get(tick.policy_id, ""))
        )
    return {offer_id: tuple(asks) for offer_id, asks in found.items()}


async def _states_at(
    offer_ids: Sequence[int], at: datetime, db: Database
) -> dict[int, SpotState]:
    """The spot state of each offer as it stood at a past ``at``: the policy
    in force then and the latest tick taken effect by then — read from the
    tables, never kept (generation ``-1``)."""
    policies = {
        row.offer_id: row
        for row in await SpotPolicy.objects.using(db)
        .filter(offer_id__in=list(offer_ids))
        .current(at)
        .all()
    }
    ticks = await db.query(
        "SELECT DISTINCT ON (offer_id) id FROM mkt_spot_ticks "
        "WHERE offer_id = ANY($1::int[]) AND effective_at <= $2 "
        "ORDER BY offer_id, seq DESC",
        list(offer_ids),
        at,
    )
    by_offer = {
        tick.offer_id: tick
        for tick in await SpotTick.objects.using(db)
        .filter(id__in=[row["id"] for row in ticks])
        .all()
    }
    states: dict[int, SpotState] = {}
    for offer_id in offer_ids:
        policy = policies.get(offer_id)
        tick = by_offer.get(offer_id)
        states[offer_id] = SpotState(
            -1,
            at,  # answers for this one instant
            () if policy is None else (_terms(policy),),
            None
            if tick is None
            else tick_ask(
                tick,
                policy.currency
                if policy is not None and policy.id == tick.policy_id
                else "",
            ),
        )
    return states


# ── The board ────────────────────────────────────────────────────────────────


@dataclass(slots=True, eq=False)
class _Board:
    """One thread's spot states in one database: the watch counter value it
    read up to, when it asks again, each offer's generation as last read
    (0: never raised — no spot state) and the states loaded at them.
    Written only by its thread."""

    seen: int = -1
    recheck_monotonic: float = 0.0
    generations: dict[int, int] = field(default_factory=dict)
    states: dict[int, SpotState] = field(default_factory=dict)


def _boards() -> dict[str, _Board]:
    boards = read_thread_slot(_BOARD_SLOT)
    if boards is None:
        boards = {}
        write_thread_slot(_BOARD_SLOT, boards)
    return boards


def _board(tag: str) -> _Board:
    boards = _boards()
    board = boards.get(tag)
    if board is None:
        board = boards[tag] = _Board()
    return board


NO_STATES: Mapping[int, SpotState] = immortal({})
"""The spot states of a view with no spot offer — one object, pinned."""


async def spot_states(
    offer_ids: Sequence[int], at: datetime, db: Database
) -> Mapping[int, SpotState]:
    """The spot state of each of ``offer_ids`` that has one, as this
    thread's board holds it for ``at`` (module docstring): no read between
    rechecks unless an offer's generation moved or ``at`` is before what the
    board answers for."""
    if not offer_ids:
        return NO_STATES
    tag = database_tag(db)
    board = _board(tag)
    generations = board.generations
    unseen = [o for o in offer_ids if o not in generations]
    if len(generations) + len(unseen) > SPOT_BOARD_CAPACITY:
        # Every offer id ever asked about would stay otherwise (offers are
        # replaced on every republish): emptied, the board reads the named
        # offers' generations outright on this ask — correct by construction.
        # Not an eviction: an offer absent from `generations` reads as "no
        # spot state" (generation 0), so an entry dropped one at a time while
        # this ask's ids are stored could answer a spot offer at its card
        # price. The whole ask is checked against the bound first.
        # bounded-map: board starts over before an ask that would not fit
        generations.clear()
        # bounded-map: the states loaded at those generations go with them
        board.states.clear()
        unseen = list(offer_ids)
    now = monotonic()
    if (
        unseen
        or now >= board.recheck_monotonic
        or SPOT_WATCH.observed_in(tag) > board.seen
    ):
        changes = await SPOT_WATCH.changed_since(db, board.seen, unseen)
        generations.update(changes.values)
        if changes.seen > board.seen:
            board.seen = changes.seen
        board.recheck_monotonic = now + SPOT_RECHECK_SECONDS
    states = board.states
    stale: list[int] = []
    for offer_id in offer_ids:
        generation = generations.get(offer_id, 0)
        if not generation:
            continue
        held = states.get(offer_id)
        if held is None or held.generation != generation:
            stale.append(offer_id)
    if stale:
        if len(states) + len(stale) > SPOT_BOARD_CAPACITY:
            # Not an eviction, for the reason above: a state dropped while
            # this ask's are stored would leave its offer out of `found`.
            # bounded-map: states start over before a load that would not fit
            states.clear()
        states.update(await load_states(stale, generations, db))
    found: dict[int, SpotState] = {}
    past: list[int] = []
    for offer_id in offer_ids:
        held = states.get(offer_id)
        if held is None:
            continue
        if held.covers(at):
            found[offer_id] = held
        else:
            past.append(offer_id)
    if past:
        found.update(await _states_at(past, at, db))
    return found or NO_STATES


def hold_states(
    db: Database,
    offer_ids: Sequence[int],
    states: Mapping[int, SpotState],
    until: float,
) -> None:
    """Put ``states`` on this thread's board for ``db`` — every other offer of
    ``offer_ids`` known to have none — and answer from it until the monotonic
    clock reaches ``until``: for a caller that knows the committed state
    without a query (a benchmark fixture over a database with no server).
    Request code never calls it. The board is stated current: its ``seen``
    is taken up to what the process has observed, so no sibling's read sends
    it back to the database."""
    tag = database_tag(db)
    board = _board(tag)
    board.recheck_monotonic = until
    board.seen = max(board.seen, SPOT_WATCH.observed_in(tag))
    for offer_id in offer_ids:
        board.generations.setdefault(offer_id, 0)
    for offer_id, state in states.items():
        board.generations[offer_id] = state.generation
        board.states[offer_id] = state


@dataclass(frozen=True, slots=True)
class BoardSize:
    """How much this thread's board for one database holds: offer
    generations and loaded states (each at most
    :data:`SPOT_BOARD_CAPACITY`)."""

    generations: int
    states: int


def board_size(db: Database) -> BoardSize:
    """This thread's board for ``db``, measured."""
    board = _board(database_tag(db))
    return BoardSize(len(board.generations), len(board.states))


def _forget(tag: str, offer_id: int) -> None:
    board = _boards().get(tag)
    if board is not None:
        board.generations.pop(offer_id, None)


async def note_posted(db: Database, offer_id: int) -> None:
    """In a writer's transaction: once it commits, this thread's board reads
    ``offer_id`` afresh on its next ask (other threads within
    :data:`SPOT_RECHECK_SECONDS`)."""
    tag = database_tag(db)
    await db.defer_effect(lambda: _forget(tag, offer_id))


# Read by every quote line from every request thread (rule 5 of
# hyperdjango.immortal), with the stale rule's enum.
for _cls in (
    SpotPrices,
    SpotAsk,
    SpotTerms,
    SpotState,
    FreshStates,
    BoardSize,
    _Board,
    OnStale,
):
    pin_class(_cls)
