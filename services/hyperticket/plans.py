"""The plans HyperTicket sells, and what they cost.

Two authorities, deliberately separate:

- :data:`PLANS` is what an organization *may do* — seats, entitlements and
  numeric caps, declared in code as ``hyperdjango.orgs`` plans. A
  ``SubscriptionPeriod`` names one of them; nothing about a plan lives in a table
  this service owns, so a limit has one definition.
- :data:`PLAN_PRICES` and :data:`RATE_CARD` are what those things *cost*: each
  plan's recurring price per calendar month (an ``hyperdjango.accrual``
  instrument the billing close prorates), and what usage past a metered cap
  costs — prices as ``Decimal``, through ``hyperdjango.pricing``. No amount is
  ever stored as an integer number of cents: a per-ticket overage of a third of
  a cent is a real price, and a cents column cannot hold it.

Every cap the product publishes is declared here, and each is enforced in
exactly one place:

============================  ==========================================
feature                       enforced by
============================  ==========================================
agent seats                   ``Plan.seats`` with ``seat_roles``, by the
                              organizations write authority
``tickets_per_month``         a metering quota on ``tickets/tickets_created``
``storage_bytes``             a metering quota on ``storage/attachment_bytes``
``api_requests_per_month``    a metering quota on ``http_requests/requests``
``ai_tokens_per_month``       a metering quota on ``ai/tokens``
``custom_fields_count``       ``check_limit`` against the schema length
``webhook_count``             ``check_limit`` at the point an integration is added
``audit_retention_days``      ``check_limit``, read by the activity-log purge
``sso_enabled``               an entitlement, not a number
============================  ==========================================

A metered cap needs no month arithmetic anywhere in the service: ``set_plan``
projects it onto the organization's meter account as a monthly quota, and
metering counts the current bucket over the whole organization subtree, so a
member's ticket counts against the organization's allowance and last month's
tickets do not.

A seat in this product is an *agent* seat, and a portal customer is also a
member of the organization. Each plan says so with ``seat_roles`` (the agent
role): ``Plan.seats`` counts only members holding it, so a helpdesk pays for the
staff it employs and not for the customers it serves. The organizations layer
enforces it on every write that could take a seat — a join, a re-role, a
reactivation — and :func:`services.hyperticket.middleware.check_agent_seat_quota`
asks the same count before the hiring form, to answer 429 with the reason.

Usage:
    from services.hyperticket.plans import PLAN_PRICES, PLANS, RATE_CARD, plan_price

    plan = await current_plan(org_id, PLANS, db=get_db())
    price = plan_price(plan.name)
"""

from datetime import datetime
from decimal import Decimal

from hyperdjango.accrual import CalendarMonth, Instrument, Schedule
from hyperdjango.billing import bind_price_list
from hyperdjango.clock import utc_now
from hyperdjango.orgs import (
    HTTP_REQUESTS_METER,
    Enforcement,
    Limit,
    Plan,
    PlanRegistry,
)
from hyperdjango.pricing import Price, RateCard, RateCardEntry
from hyperdjango.ratelimit import RateLimit

from .config import load_hyperticket_config
from .models.users import AGENT_ROLE

# The deployment's request budgets per plan tier (``HYPERTICKET_RATE_LIMIT_*``,
# site.toml, or the defaults), read from the same sources the application's
# configuration is, so each plan below carries the budget its tier grants.
_RATES = load_hyperticket_config()

# ── Meters the plans cap ─────────────────────────────────────────────────────
# Named here because a plan's metered limit and the meter definition have to
# agree; `services.hyperticket.metering` declares them from these constants.

TICKETS_METER = "tickets"
TICKETS_CREATED = "tickets_created"
TICKETS_RESOLVED = "tickets_resolved"
STORAGE_METER = "storage"
ATTACHMENT_BYTES = "attachment_bytes"
AI_METER = "ai"
AI_TOKENS = "tokens"

STARTER = "starter"
PROFESSIONAL = "professional"
ENTERPRISE = "enterprise"

UNLIMITED = -1.0

# A seat is an agent seat: only a member holding the agent role takes one, so a
# portal customer — also a member of the organization — never does.
AGENT_SEATS = frozenset({AGENT_ROLE})

PLANS = PlanRegistry()

PLANS.register(
    Plan(
        name=STARTER,
        seats=3,
        seat_roles=AGENT_SEATS,
        entitlements=frozenset(),
        limits=(
            Limit(
                "tickets_per_month",
                100,
                enforcement=Enforcement.WARN,
                meter=TICKETS_METER,
                dimension=TICKETS_CREATED,
            ),
            Limit(
                "storage_bytes",
                1_073_741_824,  # 1 GB
                enforcement=Enforcement.REJECT,
                meter=STORAGE_METER,
                dimension=ATTACHMENT_BYTES,
            ),
            Limit(
                "ai_tokens_per_month",
                0,
                enforcement=Enforcement.REJECT,
                meter=AI_METER,
                dimension=AI_TOKENS,
            ),
            Limit("custom_fields_count", 5, enforcement=Enforcement.REJECT),
            Limit(
                "api_requests_per_month",
                10_000,
                enforcement=Enforcement.THROTTLE,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
            Limit("webhook_count", 2, enforcement=Enforcement.REJECT),
            Limit("audit_retention_days", 30, enforcement=Enforcement.SOFT),
        ),
        rate_tier="starter",
        rate_limit=RateLimit(
            _RATES.rate_limit_starter, _RATES.rate_limit_window_seconds
        ),
    ),
    default=True,
)

PLANS.register(
    Plan(
        name=PROFESSIONAL,
        seats=25,
        seat_roles=AGENT_SEATS,
        entitlements=frozenset({"sso_enabled"}),
        limits=(
            Limit(
                "tickets_per_month",
                5_000,
                enforcement=Enforcement.WARN,
                overage=True,
                meter=TICKETS_METER,
                dimension=TICKETS_CREATED,
            ),
            Limit(
                "storage_bytes",
                10_737_418_240,  # 10 GB
                enforcement=Enforcement.REJECT,
                meter=STORAGE_METER,
                dimension=ATTACHMENT_BYTES,
            ),
            Limit(
                "ai_tokens_per_month",
                100_000,
                enforcement=Enforcement.THROTTLE,
                overage=True,
                meter=AI_METER,
                dimension=AI_TOKENS,
            ),
            Limit("custom_fields_count", 50, enforcement=Enforcement.REJECT),
            Limit(
                "api_requests_per_month",
                100_000,
                enforcement=Enforcement.THROTTLE,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
            Limit("webhook_count", 20, enforcement=Enforcement.REJECT),
            Limit("audit_retention_days", 365, enforcement=Enforcement.SOFT),
        ),
        rate_tier="professional",
        rate_limit=RateLimit(
            _RATES.rate_limit_professional, _RATES.rate_limit_window_seconds
        ),
    )
)

PLANS.register(
    Plan(
        name=ENTERPRISE,
        seats=0,
        seat_roles=AGENT_SEATS,
        entitlements=frozenset({"sso_enabled", "priority_support"}),
        limits=(
            Limit(
                "tickets_per_month",
                UNLIMITED,
                enforcement=Enforcement.SOFT,
                meter=TICKETS_METER,
                dimension=TICKETS_CREATED,
            ),
            Limit(
                "storage_bytes",
                UNLIMITED,
                enforcement=Enforcement.SOFT,
                meter=STORAGE_METER,
                dimension=ATTACHMENT_BYTES,
            ),
            Limit(
                "ai_tokens_per_month",
                UNLIMITED,
                enforcement=Enforcement.SOFT,
                meter=AI_METER,
                dimension=AI_TOKENS,
            ),
            Limit("custom_fields_count", UNLIMITED, enforcement=Enforcement.SOFT),
            Limit(
                "api_requests_per_month",
                UNLIMITED,
                enforcement=Enforcement.SOFT,
                meter=HTTP_REQUESTS_METER,
                dimension="requests",
            ),
            Limit("webhook_count", UNLIMITED, enforcement=Enforcement.SOFT),
            Limit("audit_retention_days", UNLIMITED, enforcement=Enforcement.SOFT),
        ),
        rate_tier="enterprise",
        rate_limit=RateLimit(
            _RATES.rate_limit_enterprise, _RATES.rate_limit_window_seconds
        ),
    )
)

PLAN_ORDER: tuple[str, ...] = (STARTER, PROFESSIONAL, ENTERPRISE)
"""Display order on the plan page — cheapest first."""


# ── Prices ───────────────────────────────────────────────────────────────────
# A plan object carries no price; asking "what does this cost" is a pricing
# question answered here, in two lists.
#
# PLAN_PRICES is what each plan costs per billing window: a recurring price, an
# accrual Instrument per plan on a calendar-month tiling. The billing close
# (`services.hyperticket.billing`) rates each plan's exact share of each month
# from the organization's subscription periods, so a mid-month change bills
# the old plan for the days it held and the new one for the rest.

PLAN_PRICES = Schedule(
    "USD",
    (
        Instrument(STARTER, Decimal("0.00"), CalendarMonth()),
        Instrument(PROFESSIONAL, Decimal("49.00"), CalendarMonth()),
        Instrument(ENTERPRISE, Decimal("149.00"), CalendarMonth()),
    ),
)
# A new price is a new Instrument of the same name with effective_from on a
# month boundary, and the old one given that instant as its effective_until:
# months already sold keep the price they were sold at.

# Declared to the doctor: `hyper doctor`'s billing checks name any plan in
# PLANS this list does not price, which would otherwise be billed as free.
bind_price_list(PLAN_PRICES)

# RATE_CARD is what usage past a metered cap costs, as Decimal amounts.

RATE_CARD = RateCard(
    entries=(
        # Overage on the Professional plan: a ticket beyond the monthly
        # allowance costs a third of a cent, which is exactly the amount an
        # integer-cents column could not have represented.
        RateCardEntry(
            meter=TICKETS_METER,
            dimension=TICKETS_CREATED,
            price=Price.per_thousand(Decimal("3.00"), unit="tickets"),
        ),
        RateCardEntry(
            meter=AI_METER,
            dimension=AI_TOKENS,
            price=Price.per_million(Decimal("0.30"), unit="tokens"),
        ),
    ),
    currency="USD",
)


def plan_price(plan_name: str, at: datetime | None = None) -> Instrument | None:
    """The recurring price of ``plan_name`` in force at ``at`` (now), or None
    when unpriced then."""
    when = utc_now() if at is None else at
    for instrument in PLAN_PRICES.instruments:
        if instrument.name == plan_name and instrument.in_force(when):
            return instrument
    return None


def overage_price(limit_meter: str, limit_dimension: str) -> Price | None:
    """What one unit past a metered cap costs, or None when the cap is hard."""
    return RATE_CARD.price_for(limit_meter, limit_dimension)


def plan_display(plan: Plan) -> dict[str, object]:
    """One plan rendered for the pricing page: caps, entitlements and price.

    The single place a plan becomes presentation, so the plan page, the API and
    the settings page all describe a plan the same way.
    """
    price = plan_price(plan.name)
    return {
        "name": plan.name,
        "price": None if price is None else price.amount,
        "currency": RATE_CARD.currency,
        "entitlements": sorted(plan.entitlements),
        # Agent seats; 0 is unlimited.
        "seats": plan.seats,
        "limits": [
            {
                "feature": limit.feature,
                "value": limit.value,
                "unlimited": limit.value == UNLIMITED,
                "enforcement": limit.enforcement.value,
                "overage": limit.overage,
                "overage_price": (
                    None
                    if not limit.overage
                    else _overage_amount(limit.meter, limit.dimension)
                ),
            }
            for limit in plan.limits
        ],
    }


def _overage_amount(meter: str, dimension: str) -> Decimal | None:
    """The rate-card amount for one unit past a metered cap."""
    price = overage_price(meter, dimension)
    return None if price is None else price.unit_price
