"""
HyperTicket — plans, quotas, pricing, analytics, export and maintenance.

Tests the plan registry's caps and how each is enforced: agent seats through
``Plan.seats`` with ``seat_roles``, ``tickets_per_month`` through a
metering quota bound to the current month, and prices through the rate card as
``Decimal`` amounts. Also covers export and the maintenance tasks.

Usage:
    uv run hyper-test hyperticket_saas
"""

# hyper-test: db_isolated

import asyncio
import json
import sys
from datetime import UTC, datetime
from decimal import Decimal

from hyperdjango import HTTPException
from hyperdjango.database import Database, set_db
from hyperdjango.metering import BucketSize
from hyperdjango.orgs import (
    Organization,
    check_limit,
    ensure_org_meters,
    org_account,
    org_usage,
    seats_available,
)
from hyperdjango.tenancy import tenant_context
from hyperdjango.testkit import hyper_setup, isolated_database_url
from services.hyperticket.members import agent_count
from services.hyperticket.metering import (
    build_engine,
    record_ticket_created,
    setup_meters,
)
from services.hyperticket.middleware import (
    check_agent_seat_quota,
    check_ticket_quota,
)
from services.hyperticket.models import TenantTheme
from services.hyperticket.models.users import AGENT_ROLE
from services.hyperticket.plans import (
    ENTERPRISE,
    PLANS,
    PROFESSIONAL,
    STARTER,
    TICKETS_CREATED,
    TICKETS_METER,
    plan_display,
    plan_price,
)
from services.hyperticket.services.export import (
    export_tickets_csv,
    export_tickets_json,
)
from services.hyperticket.tasks.maintenance import auto_close_resolved

PASS = 0
FAIL = 0
ERRORS: list[str] = []
DB_URL = isolated_database_url()


def test_true(name: str, condition: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if condition:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name}"
    if detail:
        msg += f" — {detail}"
    print(msg)
    ERRORS.append(msg)
    return False


def _now() -> datetime:
    """The current instant, timezone-aware, as metering windows require."""
    return datetime.now(UTC)


def test(name: str, got: object, expected: object) -> bool:
    global PASS, FAIL
    if got == expected:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name} — got {got!r}, expected {expected!r}"
    print(msg)
    ERRORS.append(msg)
    return False


async def run_tests() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    # The meters the plans cap, so metering can answer a quota question here
    # exactly as it does inside the server.
    engine = build_engine(db)
    await setup_meters(engine)
    await ensure_org_meters(engine)

    acme = await Organization.objects.filter(slug="acme").first()
    globex = await Organization.objects.filter(slug="globex").first()
    test_true("acme exists", acme is not None)
    if not acme:
        return

    # -----------------------------------------------------------------------
    # 1. Plans are code, not rows
    # -----------------------------------------------------------------------
    print("\n--- Plans ---")
    test("3 plans registered", len(PLANS), 3)
    test("the default plan is starter", PLANS.default, STARTER)

    pro = PLANS.get(PROFESSIONAL)
    test("professional declares 7 numeric caps", len(pro.limits), 7)
    test("professional has 25 agent seats", pro.seats, 25)
    test_true(
        "only an agent takes a seat: a portal customer never does",
        all(p.seat_roles == frozenset({AGENT_ROLE}) for p in PLANS),
    )

    # -----------------------------------------------------------------------
    # 2. The seat cap — the organizations layer's own count
    # -----------------------------------------------------------------------
    print("\n--- Seat Cap ---")
    test_true(
        "4 agents are within the seats", await seats_available(acme.id, PLANS, 4, db=db)
    )
    test_true(
        "at 25 agents every seat is taken",
        not await seats_available(acme.id, PLANS, 25, db=db),
    )

    allowed, remaining, _mode = await check_limit(
        acme.id, "nonexistent_feature", 0, PLANS, db=db
    )
    test_true("a feature no plan caps is uncapped", allowed)

    if globex:
        test_true(
            "enterprise seats are unlimited",
            await seats_available(globex.id, PLANS, 1000, db=db),
        )

    # -----------------------------------------------------------------------
    # 3. The quota checks the handlers call
    # -----------------------------------------------------------------------
    print("\n--- Quota Checks ---")
    with tenant_context(tenant_id=acme.id):
        seats_used = await agent_count(acme.id)
        test("acme occupies four agent seats", seats_used, 4)
        try:
            await check_agent_seat_quota(acme.id)
            test_true("seat check passes below the cap", True)
        except HTTPException as exc:
            test_true("seat check passes below the cap", False, exc.detail)

        try:
            await check_ticket_quota(acme.id)
            test_true("ticket quota passes below the allowance", True)
        except HTTPException as exc:
            test_true("ticket quota passes below the allowance", False, exc.detail)

    # -----------------------------------------------------------------------
    # 4. tickets_per_month is counted for the CURRENT month, by metering
    # -----------------------------------------------------------------------
    print("\n--- Monthly Ticket Allowance ---")
    period = BucketSize.MONTHLY.value
    before = await engine.check_quota(
        org_account(acme.id), TICKETS_METER, TICKETS_CREATED, period
    )
    test_true("acme has a projected ticket quota", before.limit_value > 0)
    test(
        "the projected cap is the plan's number",
        before.limit_value,
        float(pro.limit_for("tickets_per_month").value),
    )

    await record_ticket_created(acme.id)
    after = await engine.check_quota(
        org_account(acme.id), TICKETS_METER, TICKETS_CREATED, period
    )
    test(
        "recording a ticket consumes exactly one unit of the month's allowance",
        before.remaining - after.remaining,
        1.0,
    )

    now = _now()
    total = await org_usage(
        engine,
        acme.id,
        TICKETS_METER,
        TICKETS_CREATED,
        period,
        now.replace(day=1, hour=0, minute=0, second=0, microsecond=0),
        now,
    )
    test("the month's usage counts the recorded ticket", total.value_sum, 1.0)

    if globex:
        ent = await engine.check_quota(
            org_account(globex.id), TICKETS_METER, TICKETS_CREATED, period
        )
        test_true(
            "an unlimited cap projects as an infinite quota, not as no quota",
            ent.limit_value == float("inf"),
        )

    # -----------------------------------------------------------------------
    # 5. Prices are Decimal on a rate card; no cents column exists
    # -----------------------------------------------------------------------
    print("\n--- Pricing ---")
    test("starter is free", plan_price(STARTER).amount, Decimal("0.00"))
    test(
        "professional monthly price", plan_price(PROFESSIONAL).amount, Decimal("49.00")
    )
    test("enterprise monthly price", plan_price(ENTERPRISE).amount, Decimal("149.00"))

    display = plan_display(pro)
    overage = next(
        limit for limit in display["limits"] if limit["feature"] == "tickets_per_month"
    )
    test_true("the professional ticket cap allows metered overage", overage["overage"])
    test(
        "an overage of a third of a cent survives exactly",
        overage["overage_price"],
        Decimal("0.003"),
    )
    test_true(
        "the overage price is a Decimal, never a float",
        isinstance(overage["overage_price"], Decimal),
    )

    # -----------------------------------------------------------------------
    # 6. CSV/JSON export
    # -----------------------------------------------------------------------
    print("\n--- Export ---")
    if acme:
        csv_data = await export_tickets_csv(acme.id)
        test_true("CSV export non-empty", len(csv_data) > 0)
        test_true("CSV has header", "ticket_number" in csv_data)
        test_true("CSV has data rows", "ACME-" in csv_data)

        json_data = await export_tickets_json(acme.id)
        test_true("JSON export non-empty", len(json_data) > 0)
        parsed = json.loads(json_data)
        test_true("JSON has tickets array", "tickets" in parsed)
        test_true("JSON has count", parsed.get("count", 0) > 0)

    # -----------------------------------------------------------------------
    # 7. Maintenance tasks
    # -----------------------------------------------------------------------
    print("\n--- Maintenance ---")
    # A job over every organization: it enters each one's context itself.
    closed = await auto_close_resolved(
        days_threshold=0
    )  # threshold=0 to trigger on all resolved
    test_true("auto_close_resolved ran", closed >= 0)

    # -----------------------------------------------------------------------
    # 8. TenantTheme
    # -----------------------------------------------------------------------
    print("\n--- Tenant Theme ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            theme = await TenantTheme.objects.first()
            test_true("acme has theme", theme is not None)
            if theme:
                test("company name", theme.company_name_display, "Acme Corp")
                test("primary color", theme.primary_color, "#2563eb")
                test_true("has portal welcome", len(theme.portal_welcome_message) > 0)

    await db.disconnect()


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperTicket — plans, quotas, pricing, export, maintenance")
    print("=" * 60)

    print("\nSetting up database...")
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    print("Setup complete.")

    asyncio.run(run_tests())

    print(f"\n{'=' * 60}")
    total = PASS + FAIL
    print(f"HyperTicket SaaS: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print(f"{'=' * 60}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
