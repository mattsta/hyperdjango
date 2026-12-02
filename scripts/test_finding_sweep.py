# hyper-test: db_isolated
"""Remaining per-finding defects in metering, site config and Q, one case each.

What was wrong, each with its consequence:

- ``Q(_connector="XOR")`` was accepted at construction and joined into the SQL
  as ``a XOR b``. PostgreSQL has no boolean XOR, so the query failed with a
  syntax error at execution, far from the code that built the condition.
- ``MeteringMiddleware`` checked the quota before the handler and recorded the
  usage after it. For the whole handler the request's usage was invisible to
  every other check, so K concurrent requests all passed the last unit of a
  ``reject`` cap — and under an organization's limit, K members' requests did.
- ``QuotaEnforcementHook`` announced a breach on every flush that found the
  account still over its cap, so a listener that pages or emails fired once
  per flush interval for the rest of the period.
- ``ThemeColors`` admitted any character but ``)`` inside ``rgb(...)``, so a
  configured color such as ``rgb(0;} body{display:none}`` wrote its own rules
  into the ``:root`` block services render inside ``<style>``; a value was
  checked stripped and stored unstripped; font values admitted backslash
  escapes, newlines, comment openers and unterminated strings; and an env
  number went through ``int()``/``float()``, which read ``1_000`` and ``nan``.

Already closed by earlier primitives, guarded here so they stay closed:
metering idempotency keys are scoped per account; usage sums are exact
NUMERIC; ``reaggregate`` and ``close_period`` refuse unaligned ranges before
touching anything; tenant slugs are lower-case and never a reserved host label.

Run: uv run hyper-test finding_sweep
"""

import asyncio
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hyperdjango.billing import BillingWindowError, close_period
from hyperdjango.database import Database, set_db
from hyperdjango.expressions import Q
from hyperdjango.metering import (
    DimensionSpec,
    MeterAccount,
    MeterEngine,
    MeterHook,
    MeterHookContext,
    MeteringMiddleware,
    QuotaDecision,
    QuotaEnforcementHook,
)
from hyperdjango.pricing import Price, RateCard, RateCardEntry
from hyperdjango.response import Response
from hyperdjango.site_config import SiteConfig, ThemeColors, load_site_config
from hyperdjango.tenancy import Tenant
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.validation.core.validator import ValidationErrors

DB_URL = isolated_database_url()
METER = "finding_sweep"


# ── Q connectors ──────────────────────────────────────────────────────────


def test_q_xor_is_refused_at_construction() -> None:
    message = ""
    try:
        Q(Q(a=1), Q(b=2), _connector="XOR")
    except ValueError as exc:
        message = str(exc)
    check(
        "Q(_connector='XOR') is refused where it is built, naming why",
        "PostgreSQL has no boolean XOR" in message,
        message or "accepted",
    )
    both = Q(Q(a=1), Q(b=2), _connector="OR")
    check("AND and OR are still accepted", both.connector == "OR")


# ── Quota reservation ─────────────────────────────────────────────────────


def _engine(db: Database) -> MeterEngine:
    # A flush a minute away: every write in this file is one the test drives.
    with override_setting("METERING_FLUSH_INTERVAL_SECONDS", 60.0):
        return MeterEngine(db)


async def _reset(db: Database, engine: MeterEngine) -> None:
    await engine.ensure_tables()
    for table in (
        "hyper_meter_event_values",
        "hyper_meter_events",
        "hyper_meter_aggregates",
        "hyper_meter_quotas",
        "hyper_meter_accounts",
    ):
        await db.execute(f"DELETE FROM {table}")
    await engine.define_meter(
        METER,
        [
            DimensionSpec("requests", "counter", "req", "sum"),
            DimensionSpec("latency", "gauge", "ms", "avg"),
        ],
    )


async def _concurrent(
    middleware: MeteringMiddleware, accounts: list[str], fail: bool = False
) -> list[int]:
    """Run one request per account, all in flight at once; their statuses."""
    gate = asyncio.Event()
    all_in = asyncio.Event()
    arrived = 0

    def arrive() -> None:
        nonlocal arrived
        arrived += 1
        if arrived == len(accounts):
            all_in.set()

    async def handler(_request: str) -> Response:
        arrive()
        await gate.wait()
        if fail:
            raise RuntimeError("handler failed")
        return Response.text("ok")

    async def one(account: str) -> int:
        try:
            response = await middleware(account, handler)
        except RuntimeError:
            return 500
        if response.status == 429:
            arrive()
        return response.status

    tasks = [asyncio.create_task(one(account)) for account in accounts]
    # No handler returns until every request has been refused or is inside its
    # handler — the shape in which none has recorded its usage yet.
    await all_in.wait()
    gate.set()
    return list(await asyncio.gather(*tasks))


async def test_quota_counts_requests_in_flight(db: Database) -> None:
    engine = _engine(db)
    await _reset(db, engine)
    middleware = MeteringMiddleware(
        engine=engine,
        meter_name=METER,
        account_resolver=lambda request: request,
        quota_enforced=True,
    )

    await engine.set_quota("acct:one", METER, "requests", "monthly", 1, "reject")
    statuses = await _concurrent(middleware, ["acct:one"] * 5)
    check(
        "of five concurrent requests for the last unit, exactly one is allowed",
        sorted(statuses) == [200, 429, 429, 429, 429],
        str(statuses),
    )
    later = await _concurrent(middleware, ["acct:one"])
    check(
        "the recorded unit keeps the cap spent once the requests finish",
        later == [429],
        str(later),
    )

    org = "acct:org"
    await MeterAccount(account_id=org).save()
    for member in ("acct:m1", "acct:m2", "acct:m3"):
        await MeterAccount(account_id=member, parent_account_id=org).save()
    await engine.set_quota(org, METER, "requests", "monthly", 2, "reject")
    statuses = await _concurrent(middleware, ["acct:m1", "acct:m2", "acct:m3"] * 2)
    check(
        "members in flight together spend an organization's limit exactly",
        statuses.count(200) == 2 and statuses.count(429) == 4,
        str(statuses),
    )

    await engine.set_quota("acct:fail", METER, "requests", "monthly", 1, "reject")
    failed = await _concurrent(middleware, ["acct:fail"], fail=True)
    after = await _concurrent(middleware, ["acct:fail"])
    check(
        "a request that failed gives its reservation back",
        failed == [500] and after == [200],
        f"{failed} {after}",
    )
    engine.shutdown()


class _BreachSpy(MeterHook):
    def __init__(self) -> None:
        self.breaches: list[str] = []

    async def on_quota_exceeded(
        self, ctx: MeterHookContext, decision: QuotaDecision
    ) -> None:
        self.breaches.append(ctx.account_id)


async def test_quota_breach_is_announced_once(db: Database) -> None:
    engine = _engine(db)
    await _reset(db, engine)
    spy = _BreachSpy()
    engine.register_hook(QuotaEnforcementHook(engine))
    engine.register_hook(spy)
    account = "acct:storm"
    await engine.set_quota(account, METER, "requests", "monthly", 1, "warn")
    for _ in range(3):
        await engine.record_buffered(METER, account, {"requests": 1})
        await engine.flush_buffer()
    check(
        "an account that stays over its cap is announced once, not every flush",
        spy.breaches == [account],
        str(spy.breaches),
    )
    await engine.set_quota(account, METER, "requests", "monthly", 100, "warn")
    await engine.record_buffered(METER, account, {"requests": 1})
    await engine.flush_buffer()
    await engine.set_quota(account, METER, "requests", "monthly", 1, "warn")
    await engine.record_buffered(METER, account, {"requests": 1})
    await engine.flush_buffer()
    check(
        "a breach after the account was back within its limit is announced",
        spy.breaches == [account, account],
        str(spy.breaches),
    )
    engine.shutdown()


# ── Metering, billing and tenancy primitives that closed earlier ───────────


async def test_closed_metering_items(db: Database) -> None:
    engine = _engine(db)
    await _reset(db, engine)
    a = await engine.record(METER, "acct:ka", {"requests": 1}, idempotency_key="k")
    b = await engine.record(METER, "acct:kb", {"requests": 1}, idempotency_key="k")
    check(
        "an idempotency key is scoped to its account, not the whole table",
        a is not None and b is not None,
        f"{a} {b}",
    )

    for _ in range(10):
        await engine.record(METER, "acct:dec", {"latency": 0.1})
    now = datetime.now(UTC)
    result = await engine.query(
        METER,
        "acct:dec",
        "latency",
        "monthly",
        now - timedelta(days=62),
        now + timedelta(days=31),
    )
    check(
        "usage is summed exactly — ten 0.1s are 1.0, not 0.9999999999999999",
        result.exact_sum == Decimal("1.0"),
        str(result.exact_sum),
    )

    unaligned = datetime(2026, 1, 15, 12, tzinfo=UTC)
    aligned = datetime(2026, 2, 1, tzinfo=UTC)
    refused = ""
    try:
        await engine.reaggregate(METER, unaligned, aligned)
    except ValueError as exc:
        refused = str(exc)
    check(
        "reaggregate refuses a range that is not whole buckets",
        "not the start" in refused,
        refused or "accepted",
    )

    card = RateCard(
        entries=(RateCardEntry(METER, "requests", price=Price(amount=Decimal(1))),),
        currency="USD",
    )
    refused = ""
    try:
        await close_period(
            engine, "acct:ka", card, period_start=unaligned, period_end=aligned
        )
    except BillingWindowError as exc:
        refused = str(exc)
    check(
        "a period close refuses a window that is not whole buckets",
        "monthly" in refused,
        refused or "accepted",
    )
    engine.shutdown()


def test_tenant_slug_grammar() -> None:
    shouted = Tenant(name="Sweep", slug="Acme").slug
    check(
        "a tenant slug is stored lower-case, so UNIQUE is case-insensitive",
        shouted == "acme",
        shouted,
    )
    refused = False
    try:
        Tenant(name="Sweep", slug="www")
    except ValidationErrors:
        refused = True
    check("a reserved host label is refused as a tenant slug", refused)


# ── Site config CSS ───────────────────────────────────────────────────────


def _refused(build) -> bool:
    try:
        build()
    except ValueError:
        return True
    return False


def test_site_css_cannot_leave_its_declaration() -> None:
    check(
        "a color function carrying ; } { is refused",
        _refused(lambda: ThemeColors(primary="rgb(0;} body{display:none}")),
    )
    check(
        "a color with surrounding whitespace is refused, not stored unstripped",
        _refused(lambda: ThemeColors(primary=" #ffffff")),
    )
    check(
        "a real color function is still accepted",
        not _refused(lambda: ThemeColors(primary="hsl(210 50% 40% / 0.5)")),
    )
    for label, font in (
        ("a backslash escape", "Inter\\3b  x"),
        ("a newline", "Inter\n x"),
        ("a comment opener", "Inter /* x"),
        ("an unterminated string", '"Inter, sans-serif'),
    ):
        check(
            f"a font value with {label} is refused",
            _refused(lambda f=font: SiteConfig(font_family=f)),
        )
    check(
        "a quoted font stack is still accepted",
        not _refused(lambda: SiteConfig(font_family='"Bob\'s Font", sans-serif')),
    )

    # A value that reached the writer without validation still cannot leave
    # its declaration: the writer escapes what the validator refuses.
    theme = ThemeColors()
    # dynamic-attr: a frozen slotted dataclass, replaced behind its validator
    # on purpose — the case the writer's own escape exists for.
    object.__setattr__(theme, "primary", "red;} body{display:none")
    css = theme.to_css_vars()
    check(
        "the CSS writer escapes a declaration breakout it is handed",
        "} body{" not in css and "\\3b " in css and css.count("}") == 1,
        css,
    )

    os.environ["SWEEPCFG_NUMBER"] = "1_000"
    try:
        from_env = _refused(lambda: load_site_config(_NumberConfig, "SWEEPCFG"))
    finally:
        os.environ.pop("SWEEPCFG_NUMBER", None)
    check("an env integer spelled 1_000 is refused", from_env)
    os.environ["SWEEPCFG_RATIO"] = "nan"
    try:
        from_env = _refused(lambda: load_site_config(_NumberConfig, "SWEEPCFG"))
    finally:
        os.environ.pop("SWEEPCFG_RATIO", None)
    check("an env float spelled nan is refused", from_env)


@dataclass(frozen=True, slots=True)
class _NumberConfig(SiteConfig):
    number: int = 0
    ratio: float = 0.0


async def run_tests() -> None:
    print("\n── Q connectors ──")
    test_q_xor_is_refused_at_construction()
    print("\n── site config CSS ──")
    test_site_css_cannot_leave_its_declaration()
    print("\n── tenancy ──")
    test_tenant_slug_grammar()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── quota reservation ──")
        await test_quota_counts_requests_in_flight(db)
        await test_quota_breach_is_announced_once(db)
        print("\n── closed metering and billing items ──")
        await test_closed_metering_items(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
