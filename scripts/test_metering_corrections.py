# hyper-test: db_isolated
"""Signed metering corrections: recorded usage can be lowered, exactly once.

The meter engine only ever accepted non-negative counter values, so usage that
was recorded and later found wrong — an accepted dispute, a provider's report
below what the response trailer said — could not be reflected anywhere: the
usage page, the quota and the next bill all kept the uncorrected total.

``MeterEngine.correct`` records a correction as its own append-only row naming
what it corrects (an event by its idempotency key, or one whole bucket), with
a signed delta per counter dimension, and folds the deltas into the aggregate
buckets in the same transaction, so every reader sees the corrected total.

What this proves, against a real database:

- a correction lowers the total every reader sees, at every bucket the event
  landed in, without touching the event count; a window correction lands at
  its grain and coarser only;
- a replay of the same correction writes nothing; the key reused for another
  correction is refused by name;
- a correction into a closed billing window produces ADJUSTMENT lines through
  the normal close — including back to a total the window held before and all
  the way to zero — and never edits a posted line;
- a correction below zero (the event's own value, or a bucket's total) is
  refused by name and writes nothing;
- a gauge or distribution dimension is refused by name;
- a member's correction rolls up to the organization's totals; a correction
  keeps its tenant's kind beside its id (the corrected event's, else the
  active one), so organization 71 and plain tenant 71 stay apart;
- the current period's quota headroom reflects a correction at the next check;
- corrections racing buffered events and their flush leave aggregates equal to
  events plus corrections, and a rebuild from raw rows reproduces them;
- a daily close cannot see a monthly correction and is refused;
- a close that read the total before a correction (paused on its own
  thread) holds the usage close lock, so the correction's re-close queues
  behind it (seen waiting in pg_stat_activity) and the window bills the
  corrected total; a retried correction whose event retention deleted is a
  replay.

Run: uv run hyper-test metering_corrections
"""

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.billing import BillingWindowError, PeriodClose, close_period
from hyperdjango.database import Database, set_db
from hyperdjango.metering import (
    BucketSize,
    CorrectionBelowZeroError,
    CorrectionKeyConflictError,
    CorrectionOnMeasureError,
    CorrectionTargetError,
    CorrectsEvent,
    CorrectsWindow,
    DimensionSpec,
    MeterCorrectionOutcome,
    MeterEngine,
    MeterHook,
    _meter_corrections_total,
    member_account,
    org_account,
)
from hyperdjango.orgs.metering import (
    provision_member_account,
    provision_org_account,
)
from hyperdjango.orgs.plans import add_month
from hyperdjango.pricing import (
    ChargeKind,
    ChargeRecord,
    Price,
    RateCard,
    RateCardEntry,
    ensure_pricing_tables,
)
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.tenancy import TenantKind, tenant_context
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.pgactivity import BackendMatch, count_backends

DB_URL = isolated_database_url()

METER = "correction_llm"
TOKENS = "tokens"
REQUESTS = "requests"
STORAGE = "storage"
LATENCY = "latency"

ORG_ID = 8800
ALICE_ID = 8801
ORG = org_account(ORG_ID)
ALICE = member_account(ALICE_ID, ORG_ID)

# A close reads only a settled window: the month before last.
_NOW = datetime.now(UTC)
_THIS_MONTH = _NOW.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
PERIOD_START = (_THIS_MONTH - timedelta(days=1)).replace(day=1)
PERIOD_START = (PERIOD_START - timedelta(days=1)).replace(day=1)
PERIOD_END = add_month(PERIOD_START)
USED_AT = PERIOD_START + timedelta(days=2, hours=5, minutes=17)

# One cent a token: amounts are the quantities in cents, easy to read.
CARD = RateCard(
    entries=(
        RateCardEntry(
            METER, TOKENS, price=Price(amount=Decimal("0.01"), per=Decimal(1))
        ),
    ),
    currency="USD",
)


class Witness(MeterHook):
    def __init__(self) -> None:
        self.seen: list[MeterCorrectionOutcome] = []

    async def on_correction(self, outcome: MeterCorrectionOutcome) -> None:
        self.seen.append(outcome)


async def _total(
    engine: MeterEngine, account: str, period: str, dimension: str = TOKENS
) -> Decimal:
    start = PERIOD_START
    end = PERIOD_END
    if period == "daily":
        start = USED_AT.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
    elif period == "hourly":
        start = USED_AT.replace(minute=0, second=0, microsecond=0)
        end = start + timedelta(hours=1)
    return (await engine.query(METER, account, dimension, period, start, end)).exact_sum


async def _count(engine: MeterEngine, account: str) -> int:
    return (
        await engine.query(METER, account, TOKENS, "monthly", PERIOD_START, PERIOD_END)
    ).value_count


async def _corrections(db: Database, account: str) -> int:
    return await db.query_val(
        "SELECT count(*) FROM hyper_meter_corrections WHERE account_id = $1", account
    )


def _applied() -> int:
    return _meter_corrections_total.value(("applied",)) or 0


# ── lowering a total ─────────────────────────────────────────────────────────


async def test_a_correction_lowers_every_total(
    engine: MeterEngine, db: Database
) -> None:
    account = "acct:lower"
    await engine.record(
        METER,
        account,
        {TOKENS: 100, REQUESTS: 1},
        idempotency_key="req-1",
        recorded_at=USED_AT,
    )
    applied_before = _applied()
    witness = Witness()
    engine.register_hook(witness)
    outcome = await engine.correct(
        METER,
        account,
        CorrectsEvent("req-1"),
        {TOKENS: -30},
        idempotency_key="dispute-1",
        reason="accepted dispute: 30 tokens never delivered",
    )
    check("the correction is applied", outcome.applied, f"{outcome!r}")
    check(
        "it lands where the event did",
        outcome.grain is BucketSize.HOURLY and outcome.applies_at == USED_AT,
        f"grain={outcome.grain} at={outcome.applies_at}",
    )
    for period in ("hourly", "daily", "monthly"):
        got = await _total(engine, account, period)
        check(f"the {period} total is corrected", got == 70, f"total={got}")
    check(
        "a correction is not an event: the count is unchanged",
        await _count(engine, account) == 1,
        f"count={await _count(engine, account)}",
    )
    check(
        "the dimension it did not name is untouched",
        await _total(engine, account, "monthly", REQUESTS) == 1,
    )
    export = await engine.export_period(METER, account, PERIOD_START, PERIOD_END)
    check(
        "export_period reads the corrected total",
        export.dimensions[TOKENS].exact_sum == 70,
        str(export.dimensions[TOKENS].exact_sum),
    )
    check(
        "the correction is counted as applied",
        _applied() == applied_before + 1,
        f"before={applied_before} after={_applied()}",
    )
    check(
        "its hook heard it once, after commit",
        len(witness.seen) == 1
        and witness.seen[0].correction_id == outcome.correction_id,
        f"seen={witness.seen!r}",
    )
    engine._hooks.remove(witness)

    # A window correction is a statement about its window, not its hours.
    window = await engine.correct(
        METER,
        account,
        CorrectsWindow(BucketSize.MONTHLY, PERIOD_START),
        {TOKENS: -10},
        idempotency_key="credit-1",
        reason="goodwill credit for the month",
    )
    check("a window correction applies", window.applied)
    check(
        "the month sees it",
        await _total(engine, account, "monthly") == 60,
        str(await _total(engine, account, "monthly")),
    )
    check(
        "the day inside it does not",
        await _total(engine, account, "daily") == 70,
        str(await _total(engine, account, "daily")),
    )


# ── idempotency ──────────────────────────────────────────────────────────────


async def test_a_replay_writes_nothing(engine: MeterEngine, db: Database) -> None:
    account = "acct:replay"
    await engine.record(
        METER, account, {TOKENS: 50}, idempotency_key="r-1", recorded_at=USED_AT
    )
    first = await engine.correct(
        METER,
        account,
        CorrectsEvent("r-1"),
        {TOKENS: -5},
        idempotency_key="fix",
        reason="provider reported 45",
    )
    again = await engine.correct(
        METER,
        account,
        CorrectsEvent("r-1"),
        {TOKENS: -5},
        idempotency_key="fix",
        reason="provider reported 45",
    )
    check("the first applies", first.applied)
    check(
        "the replay does not, and names the same correction",
        not again.applied and again.correction_id == first.correction_id,
        f"{again!r}",
    )
    check(
        "the total moved once",
        await _total(engine, account, "monthly") == 45,
        str(await _total(engine, account, "monthly")),
    )
    check("one correction row", await _corrections(db, account) == 1)

    for label, deltas, reason in (
        ("another delta", {TOKENS: -6}, "provider reported 45"),
        ("another reason", {TOKENS: -5}, "something else"),
    ):
        try:
            await engine.correct(
                METER,
                account,
                CorrectsEvent("r-1"),
                deltas,
                idempotency_key="fix",
                reason=reason,
            )
            check(f"the key reused with {label} is refused", False, "accepted")
        except CorrectionKeyConflictError as exc:
            check(
                f"the key reused with {label} is refused by name",
                "fix" in str(exc),
                str(exc),
            )
    check(
        "and nothing moved",
        await _total(engine, account, "monthly") == 45,
        str(await _total(engine, account, "monthly")),
    )

    # Two concurrent submissions of one correction: exactly one applies.
    await engine.record(
        METER, account, {TOKENS: 20}, idempotency_key="r-2", recorded_at=USED_AT
    )
    both = await asyncio.gather(
        *(
            engine.correct(
                METER,
                account,
                CorrectsEvent("r-2"),
                {TOKENS: -20},
                idempotency_key="race",
                reason="duplicate request",
            )
            for _ in range(2)
        )
    )
    check(
        "of two concurrent submissions exactly one applies",
        sorted(o.applied for o in both) == [False, True],
        f"{[o.applied for o in both]}",
    )

    # Retention deletes an event after its correction was stored: a retried
    # correction is still that correction's replay, not a missing target.
    # (Its own account, a year back, outside every window a later rebuild
    # reads.)
    aged = "acct:retention"
    aged_at = USED_AT - timedelta(days=365)
    await engine.record(
        METER, aged, {TOKENS: 8}, idempotency_key="old-1", recorded_at=aged_at
    )
    stored = await engine.correct(
        METER,
        aged,
        CorrectsEvent("old-1"),
        {TOKENS: -2},
        idempotency_key="old-fix",
        reason="provider reported 6",
    )
    await db.execute(
        "DELETE FROM hyper_meter_events WHERE account_id = $1 AND "
        "idempotency_key = 'old-1'",
        aged,
    )
    try:
        retried = await engine.correct(
            METER,
            aged,
            CorrectsEvent("old-1"),
            {TOKENS: -2},
            idempotency_key="old-fix",
            reason="provider reported 6",
        )
        replayed = (
            stored.applied
            and not retried.applied
            and retried.correction_id == stored.correction_id
        )
        detail = repr(retried)
    except CorrectionTargetError as exc:
        replayed, detail = False, f"refused: {exc}"
    check(
        "a retried correction whose event retention deleted is its replay",
        replayed,
        detail,
    )
    check(
        "and the total moved once",
        await _total(engine, account, "monthly") == 45,
        str(await _total(engine, account, "monthly")),
    )


# ── billing ──────────────────────────────────────────────────────────────────


async def _lines(account: str) -> list[ChargeRecord]:
    return await ChargeRecord.objects.filter(account_id=account).order_by("id").all()


async def test_a_closed_window_is_adjusted(engine: MeterEngine, db: Database) -> None:
    account = "acct:bill"
    await engine.record(
        METER, account, {TOKENS: 1000}, idempotency_key="b-1", recorded_at=USED_AT
    )
    first = await close_period(
        engine, account, CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )
    check("the window closes to one PERIOD line", first.written == 1)
    posted = (await _lines(account))[0]

    # 1000 → 600 → 1000 → 600 → 0: every step back to a total the window
    # held before must still be written.
    steps = (
        ("c-1", -400, Decimal("-4.00"), 600),
        ("c-2", 400, Decimal("4.00"), 1000),
        ("c-3", -400, Decimal("-4.00"), 600),
        ("c-4", -600, Decimal("-6.00"), 0),
    )
    for key, delta, amount, total in steps:
        await engine.correct(
            METER,
            account,
            CorrectsEvent("b-1"),
            {TOKENS: delta},
            idempotency_key=key,
            reason=f"step {key}",
        )
        close = await close_period(
            engine, account, CARD, period_start=PERIOD_START, period_end=PERIOD_END
        )
        written = close.records
        check(
            f"{key}: the re-close writes one ADJUSTMENT of {amount}",
            len(written) == 1
            and written[0].kind is ChargeKind.ADJUSTMENT
            and written[0].amount == amount.quantize(written[0].amount),
            f"{[(r.kind, r.amount) for r in written]}",
        )
        lines = await _lines(account)
        billed = sum((line.quantity for line in lines), Decimal(0))
        check(
            f"{key}: the window's lines now bill {total}",
            billed == total,
            f"billed={billed}",
        )
        again = await close_period(
            engine, account, CARD, period_start=PERIOD_START, period_end=PERIOD_END
        )
        check(f"{key}: closing again writes nothing", again.written == 0)
    check(
        "a window corrected to nothing reports no charge",
        close.charges == [],
        f"{close.charges!r}",
    )
    first_line = (await _lines(account))[0]
    check(
        "the posted PERIOD line was never edited",
        first_line.id == posted.id
        and first_line.quantity == posted.quantity
        and first_line.amount == posted.amount
        and first_line.updated_at == posted.updated_at,
        f"{first_line.quantity} {first_line.amount}",
    )


class _PausedAfterRead(MeterEngine):
    """An engine whose usage read stops until ``gate`` opens: a close that
    has read the window's total and not yet written its lines. Its close runs
    on a thread of its own, as a request of the server's would."""

    def __init__(self, db: Database, reached: threading.Event, gate: threading.Event):
        super().__init__(db)
        self.reached = reached
        self.gate = gate

    async def query(self, *args, **kwargs):
        result = await super().query(*args, **kwargs)
        self.reached.set()
        await asyncio.to_thread(self.gate.wait, _RACE_BOUND_S)
        return result


#: The bound on each wait of the stale-close race; none is reached when the
#: code is right (each wait ends on its condition).
_RACE_BOUND_S = 30.0


def _close_on_its_own_thread(engine: MeterEngine, account: str) -> PeriodClose:
    """One close on a thread and event loop of its own — its transaction
    state is that thread's, as a server request's is."""
    return asyncio.run(
        close_period(
            engine,
            account,
            CARD,
            period_start=PERIOD_START,
            period_end=PERIOD_END,
            rollup=False,
        )
    )


async def test_a_stale_close_cannot_undo_a_correction(
    engine: MeterEngine, db: Database
) -> None:
    """A close that read the total before a correction cannot write after the
    correction's own re-close: the usage close lock is taken before the read,
    so the re-close waits for it (and the stale close's "adjustment" never
    puts the old total back)."""
    account = "acct:stale"
    await engine.record(
        METER, account, {TOKENS: 100}, idempotency_key="s-1", recorded_at=USED_AT
    )
    await close_period(
        engine,
        account,
        CARD,
        period_start=PERIOD_START,
        period_end=PERIOD_END,
        rollup=False,
    )
    reached, gate = threading.Event(), threading.Event()
    stale = _PausedAfterRead(db, reached, gate)
    first = asyncio.create_task(
        asyncio.to_thread(_close_on_its_own_thread, stale, account)
    )
    await asyncio.to_thread(reached.wait, _RACE_BOUND_S)
    await engine.correct(
        METER,
        account,
        CorrectsEvent("s-1"),
        {TOKENS: -40},
        idempotency_key="s-fix",
        reason="provider reported 60",
    )
    reclose = asyncio.create_task(
        asyncio.to_thread(_close_on_its_own_thread, engine, account)
    )
    waiting = BackendMatch(
        this_database=True, waiting_on_lock=True, query_like="%pg_advisory_xact_lock%"
    )

    async def settled_or_waiting() -> bool:
        return reclose.done() or await count_backends(db, waiting) >= 1

    await await_until(
        settled_or_waiting, timeout_s=_RACE_BOUND_S, desc="the re-close ran or queued"
    )
    queued = not reclose.done()
    gate.set()
    await first
    await reclose
    lines = await _lines(account)
    billed = sum((line.quantity for line in lines), Decimal(0))
    check(
        "the correction's re-close queued behind the close that had read the "
        "old total, and the window bills the corrected 60",
        queued and billed == 60,
        f"queued={queued} billed={billed} "
        f"lines={[(line.kind, line.quantity) for line in lines]}",
    )


async def test_a_fine_close_cannot_hide_a_coarse_correction(
    engine: MeterEngine, db: Database
) -> None:
    account = "acct:grain"
    await engine.record(
        METER, account, {TOKENS: 100}, idempotency_key="g-1", recorded_at=USED_AT
    )
    await engine.correct(
        METER,
        account,
        CorrectsWindow(BucketSize.MONTHLY, PERIOD_START),
        {TOKENS: -40},
        idempotency_key="g-credit",
        reason="monthly credit",
    )
    try:
        await close_period(
            engine,
            account,
            CARD,
            period_start=PERIOD_START,
            period_end=PERIOD_END,
            period="daily",
        )
        check("a daily close over a monthly correction is refused", False, "closed")
    except BillingWindowError as exc:
        check(
            "a daily close over a monthly correction is refused by name",
            "coarser than daily" in str(exc),
            str(exc),
        )
    close = await close_period(
        engine, account, CARD, period_start=PERIOD_START, period_end=PERIOD_END
    )
    check(
        "the monthly close bills the corrected total",
        close.total() == Decimal("0.60"),
        str(close.total()),
    )


# ── refusals ─────────────────────────────────────────────────────────────────


async def test_below_zero_is_refused(engine: MeterEngine, db: Database) -> None:
    account = "acct:floor"
    await engine.record(
        METER, account, {TOKENS: 10}, idempotency_key="f-1", recorded_at=USED_AT
    )
    await engine.record(
        METER, account, {TOKENS: 90}, idempotency_key="f-2", recorded_at=USED_AT
    )
    refused_before = _meter_corrections_total.value(("refused",)) or 0
    try:
        await engine.correct(
            METER,
            account,
            CorrectsEvent("f-1"),
            {TOKENS: -11},
            idempotency_key="too-much",
            reason="more than the event",
        )
        check("an event corrected below zero is refused", False, "applied")
    except CorrectionBelowZeroError as exc:
        check(
            "an event corrected below zero is refused by name",
            "f-1" in str(exc) and TOKENS in str(exc),
            str(exc),
        )
    # The whole value may go; a second correction may not spend it again.
    await engine.correct(
        METER,
        account,
        CorrectsEvent("f-1"),
        {TOKENS: -10},
        idempotency_key="all-of-it",
        reason="nothing delivered",
    )
    try:
        await engine.correct(
            METER,
            account,
            CorrectsEvent("f-1"),
            {TOKENS: -1},
            idempotency_key="again",
            reason="twice",
        )
        check("an event already at zero is refused", False, "applied")
    except CorrectionBelowZeroError:
        check("an event already at zero is refused", True)
    try:
        await engine.correct(
            METER,
            account,
            CorrectsWindow(BucketSize.MONTHLY, PERIOD_START),
            {TOKENS: -91},
            idempotency_key="window-too-much",
            reason="too much",
        )
        check("a window corrected below zero is refused", False, "applied")
    except CorrectionBelowZeroError as exc:
        check(
            "a window corrected below zero is refused by name",
            "monthly" in str(exc),
            str(exc),
        )
    check(
        "nothing of a refused correction was written",
        await _corrections(db, account) == 1
        and await _total(engine, account, "monthly") == 90,
        f"rows={await _corrections(db, account)}",
    )
    check(
        "the refusals are counted",
        (_meter_corrections_total.value(("refused",)) or 0) == refused_before + 3,
    )

    for label, target, error in (
        ("no event under the key", CorrectsEvent("nope"), CorrectionTargetError),
        (
            "a window that is not a whole bucket",
            CorrectsWindow(BucketSize.DAILY, USED_AT),
            CorrectionTargetError,
        ),
    ):
        try:
            await engine.correct(
                METER,
                account,
                target,
                {TOKENS: -1},
                idempotency_key=f"bad-{label}",
                reason="bad target",
            )
            check(f"{label} is refused", False, "applied")
        except error as exc:
            check(f"{label} is refused by name", True, str(exc))


async def test_measures_are_refused(engine: MeterEngine, db: Database) -> None:
    account = "acct:gauge"
    await engine.record(
        METER,
        account,
        {STORAGE: 500, LATENCY: 12.5},
        idempotency_key="m-1",
        recorded_at=USED_AT,
    )
    for dimension, kind in ((STORAGE, "gauge"), (LATENCY, "distribution")):
        try:
            await engine.correct(
                METER,
                account,
                CorrectsEvent("m-1"),
                {dimension: -1},
                idempotency_key=f"m-{dimension}",
                reason="wrong reading",
            )
            check(f"a {kind} correction is refused", False, "applied")
        except CorrectionOnMeasureError as exc:
            check(
                f"a {kind} correction is refused by name",
                dimension in str(exc) and kind in str(exc),
                str(exc),
            )
    check("nothing was written", await _corrections(db, account) == 0)


# ── rollup ───────────────────────────────────────────────────────────────────


async def test_a_member_correction_rolls_up(engine: MeterEngine, db: Database) -> None:
    await provision_org_account(ORG_ID)
    await provision_member_account(ALICE_ID, ORG_ID)
    await engine.record(
        METER, ALICE, {TOKENS: 100}, idempotency_key="a-1", recorded_at=USED_AT
    )
    await engine.correct(
        METER,
        ALICE,
        CorrectsEvent("a-1"),
        {TOKENS: -25},
        idempotency_key="a-fix",
        reason="dispute",
    )
    org_total = await engine.query_hierarchy(
        METER, ORG, TOKENS, "monthly", PERIOD_START, PERIOD_END
    )
    check(
        "the organization's rollup is corrected",
        org_total.exact_sum == 75,
        str(org_total.exact_sum),
    )
    children = await engine.query_children(
        METER, ORG, TOKENS, "monthly", PERIOD_START, PERIOD_END
    )
    check(
        "and the member's row in the breakdown",
        children[ALICE].exact_sum == 75,
        str(children[ALICE].exact_sum),
    )


async def test_a_correction_keeps_its_tenants_kind(
    engine: MeterEngine, db: Database
) -> None:
    """One id, two id spaces: a correction of an event recorded in
    organization 71 is stored in organization 71 — not plain tenant 71 —
    and one made inside plain tenant 71 is stored in it; the buckets it
    creates carry the same kind and id."""
    account = "acct:kinds"
    with tenant_context(71, kind=TenantKind.ORGANIZATION):
        await engine.record(
            METER, account, {TOKENS: 50}, idempotency_key="k-1", recorded_at=USED_AT
        )
    await engine.correct(
        METER,
        account,
        CorrectsEvent("k-1"),
        {TOKENS: -5},
        idempotency_key="k-fix-event",
        reason="dispute",
    )
    with tenant_context(71):
        await engine.correct(
            METER,
            account,
            CorrectsWindow(BucketSize.MONTHLY, PERIOD_START),
            {TOKENS: -5},
            idempotency_key="k-fix-window",
            reason="credit",
        )
    stored = {
        row["idempotency_key"]: (row["tenant_kind"], row["tenant_id"])
        for row in await db.query(
            "SELECT idempotency_key, tenant_kind, tenant_id "
            "FROM hyper_meter_corrections WHERE account_id = $1",
            account,
        )
    }
    check(
        "a correction of an event takes the event's tenant, kind and id; one "
        "made inside a plain tenant with the same id is that plain tenant's",
        stored == {"k-fix-event": ("org", 71), "k-fix-window": ("tenant", 71)},
        repr(stored),
    )
    pairs = {
        (row["tenant_kind"], row["tenant_id"])
        for row in await db.query(
            "SELECT tenant_kind, tenant_id FROM hyper_meter_aggregates "
            "WHERE account_id = $1",
            account,
        )
    }
    check(
        "every bucket of the account names a kind with its id (the event's)",
        pairs == {("org", 71)},
        repr(pairs),
    )


# ── quotas ───────────────────────────────────────────────────────────────────


async def test_current_headroom_reflects_a_correction(
    engine: MeterEngine, db: Database
) -> None:
    account = "acct:quota"
    await engine.set_quota(account, METER, TOKENS, "monthly", 100, "reject")
    await engine.record(METER, account, {TOKENS: 100}, idempotency_key="q-1")
    over = await engine.check_quota(account, METER, TOKENS, "monthly")
    check("at the cap the next unit is refused", not over.allowed, f"{over!r}")
    await engine.correct(
        METER,
        account,
        CorrectsEvent("q-1"),
        {TOKENS: -50},
        idempotency_key="q-fix",
        reason="half was never delivered",
    )
    after = await engine.check_quota(account, METER, TOKENS, "monthly")
    check(
        "after the correction the headroom is back",
        after.allowed and after.remaining == 50,
        f"{after!r}",
    )


# ── concurrency ──────────────────────────────────────────────────────────────


async def _snapshot(
    db: Database, account: str
) -> list[tuple[str, datetime, Decimal, int]]:
    rows = await db.query(
        "SELECT a.bucket_size, a.bucket_start, a.value_sum, a.value_count "
        "FROM hyper_meter_aggregates a JOIN hyper_meter_dimensions d "
        "ON d.id = a.dimension_id WHERE a.account_id = $1 AND d.name = $2 "
        "ORDER BY 1, 2",
        account,
        TOKENS,
    )
    return [
        (str(r["bucket_size"]), r["bucket_start"], r["value_sum"], r["value_count"])
        for r in rows
    ]


async def test_corrections_racing_events_stay_exact(
    engine: MeterEngine, db: Database
) -> None:
    account = "acct:race"
    durable = 20
    for n in range(durable):
        await engine.record(
            METER,
            account,
            {TOKENS: 10},
            idempotency_key=f"d-{n}",
            recorded_at=USED_AT + timedelta(minutes=n),
        )

    async def buffered(n: int) -> None:
        await engine.record_buffered(
            METER,
            account,
            {TOKENS: 5},
            idempotency_key=f"b-{n}",
            recorded_at=USED_AT + timedelta(minutes=n),
        )
        if n % 7 == 0:
            await engine.flush_buffer()

    async def corrected(n: int) -> None:
        await engine.correct(
            METER,
            account,
            CorrectsEvent(f"d-{n}"),
            {TOKENS: -3},
            idempotency_key=f"x-{n}",
            reason="race",
        )

    await asyncio.gather(
        *(buffered(n) for n in range(40)),
        *(corrected(n) for n in range(durable)),
    )
    await engine.flush_buffer()
    expected = durable * 10 + 40 * 5 - durable * 3
    got = await _total(engine, account, "monthly")
    check(
        "the month is events plus corrections, exactly",
        got == expected,
        f"got={got} expected={expected}",
    )
    hours = await engine.query(
        METER, account, TOKENS, "hourly", PERIOD_START, PERIOD_END
    )
    check(
        "the hours sum to the same total",
        hours.exact_sum == expected,
        f"hours={hours.exact_sum}",
    )
    check(
        "the count is the events alone",
        await _count(engine, account) == durable + 40,
        str(await _count(engine, account)),
    )
    before = await _snapshot(db, account)
    await engine.reaggregate(METER, PERIOD_START, PERIOD_END)
    after = await _snapshot(db, account)
    check(
        "a rebuild from events and corrections reproduces every bucket",
        before == after and len(before) > 0,
        f"before={before[:3]} after={after[:3]}",
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_pricing_tables(db)
        await engine.define_meter(
            METER,
            [
                DimensionSpec(TOKENS, "counter", "tokens", "sum"),
                DimensionSpec(REQUESTS, "counter", "requests", "sum"),
                DimensionSpec(STORAGE, "gauge", "bytes", "last"),
                DimensionSpec(LATENCY, "distribution", "ms", "avg"),
            ],
        )
        _tel_metrics.enable()

        print("\n── a correction lowers what every reader sees ──")
        await test_a_correction_lowers_every_total(engine, db)
        await test_a_member_correction_rolls_up(engine, db)
        await test_a_correction_keeps_its_tenants_kind(engine, db)
        await test_current_headroom_reflects_a_correction(engine, db)

        print("\n── once, and only once ──")
        await test_a_replay_writes_nothing(engine, db)

        print("\n── refused by name ──")
        await test_below_zero_is_refused(engine, db)
        await test_measures_are_refused(engine, db)

        print("\n── billing: adjustments, never edits ──")
        await test_a_closed_window_is_adjusted(engine, db)
        await test_a_stale_close_cannot_undo_a_correction(engine, db)
        await test_a_fine_close_cannot_hide_a_coarse_correction(engine, db)

        print("\n── under concurrency ──")
        await test_corrections_racing_events_stay_exact(engine, db)
        engine.shutdown()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
