"""The meters HyperTicket records against.

Three meters are the service's own — tickets, attachment storage, AI tokens.
The fourth, ``http_requests``, belongs to the organizations layer and is
declared and recorded by it, so API-request counting is not re-implemented here.

Quotas are not configured in this module and not stored in a table. A plan's
metered :class:`~hyperdjango.orgs.Limit` is projected onto the organization's
meter account by ``set_plan``, and ``MeterEngine.check_quota`` enforces it over
the organization's whole account subtree — which is what makes a monthly
allowance actually monthly, and makes one member's usage count against the
organization's shared cap.

``storage_bytes`` is capped per calendar month, like every other metered cap:
metering buckets usage by period, so the number the cap binds is bytes uploaded
in the current month rather than bytes resident forever.

Usage:
    from services.hyperticket.metering import setup_meters, record_ticket_created

    engine = await setup_meters()
    await record_ticket_created(org_id)
"""

from hyperdjango.logging import logger
from hyperdjango.metering import (
    DimensionSpec,
    MeterEngine,
    QuotaDecision,
    enforce_quota,
    get_meter_engine,
    set_meter_engine,
)
from hyperdjango.orgs import ensure_org_meters, org_account
from hyperdjango.tenancy import TenantKind, TenantRef

from .plans import (
    AI_METER,
    AI_TOKENS,
    ATTACHMENT_BYTES,
    STORAGE_METER,
    TICKETS_CREATED,
    TICKETS_METER,
    TICKETS_RESOLVED,
)

METER_DEFINITIONS: list[tuple[str, str, list[DimensionSpec]]] = [
    (
        TICKETS_METER,
        "Ticket creation and resolution tracking",
        [
            DimensionSpec(
                name=TICKETS_CREATED,
                dimension_type="counter",
                unit="tickets",
                default_agg="sum",
            ),
            DimensionSpec(
                name=TICKETS_RESOLVED,
                dimension_type="counter",
                unit="tickets",
                default_agg="sum",
            ),
            DimensionSpec(
                name="response_time_ms",
                dimension_type="distribution",
                unit="ms",
                default_agg="avg",
            ),
            DimensionSpec(
                name="resolution_ms",
                dimension_type="distribution",
                unit="ms",
                default_agg="avg",
            ),
        ],
    ),
    (
        STORAGE_METER,
        "Attachment storage tracking",
        [
            DimensionSpec(
                name=ATTACHMENT_BYTES,
                dimension_type="counter",
                unit="bytes",
                default_agg="sum",
            ),
        ],
    ),
    (
        AI_METER,
        "AI triage and moderation token usage",
        [
            DimensionSpec(
                name=AI_TOKENS,
                dimension_type="counter",
                unit="tokens",
                default_agg="sum",
            ),
        ],
    ),
]


def build_engine(db=None) -> MeterEngine:
    """The process's meter engine, published as the global one.

    Constructed without I/O so it can be built at import time and handed to
    ``install_organizations``; :func:`setup_meters` does the database work at
    startup.
    """
    engine = MeterEngine(db)
    set_meter_engine(engine)
    return engine


async def setup_meters(engine: MeterEngine) -> MeterEngine:
    """Create the metering tables and declare every meter a plan can cap.

    Includes the organizations layer's own meter: a plan here caps
    ``api_requests_per_month`` against it, and projecting a cap onto a meter
    nothing declared is an error rather than a silently unenforced limit.
    """
    await engine.ensure_tables()
    await ensure_org_meters(engine)

    for meter_name, description, dimensions in METER_DEFINITIONS:
        await engine.define_meter(meter_name, dimensions, description=description)

    logger.info("Metering: {n} meters defined", n=len(METER_DEFINITIONS) + 1)
    return engine


# ── Recording ────────────────────────────────────────────────────────────────
# Every recorder writes against the ORGANIZATION account, because these are
# organization facts: a ticket belongs to the helpdesk, not to whoever happened
# to file it. Per-member rollup already happens for requests, which the
# organizations layer records against the member account.


async def record_ticket_created(org_id: int) -> None:
    """Count one ticket against the organization's monthly allowance."""
    await _record(TICKETS_METER, org_id, {TICKETS_CREATED: 1})


async def record_ticket_resolved(org_id: int, resolution_ms: float) -> None:
    """Count one resolution, with how long it took."""
    await _record(
        TICKETS_METER,
        org_id,
        {TICKETS_RESOLVED: 1, "resolution_ms": resolution_ms},
    )


async def record_attachment_bytes(org_id: int, size_bytes: int) -> None:
    """Count an upload against the organization's storage allowance."""
    await _record(STORAGE_METER, org_id, {ATTACHMENT_BYTES: float(size_bytes)})


async def record_ai_tokens(org_id: int, tokens: int) -> None:
    """Count AI tokens an adapter spent for this organization."""
    await _record(AI_METER, org_id, {AI_TOKENS: float(tokens)})


async def _record(meter: str, org_id: int, dimensions: dict[str, float]) -> None:
    """Record one event against an organization's meter account.

    A no-op when no engine is configured, so a test or a management command
    that never started metering still runs the product code unchanged.
    """
    engine = get_meter_engine()
    if engine is None:
        return
    await engine.record(
        meter,
        org_account(org_id),
        dimensions,
        tenant=TenantRef(org_id, kind=TenantKind.ORGANIZATION),
    )


async def enforce_meter_quota(
    org_id: int,
    meter: str,
    dimension: str,
    *,
    amount: float = 1.0,
    status: int = 429,
) -> QuotaDecision | None:
    """Refuse ``amount`` more of ``dimension`` once the organization's
    monthly allowance would be crossed — the platform's ``enforce_quota``,
    against the organization's account.

    Returns None when metering is not configured, else the decision. The
    decision counts the whole organization subtree for the current month, so
    it is the answer for the organization rather than for the member making
    the request. A rejecting cap raises ``QuotaExceeded`` with ``status``,
    ``Retry-After`` set to the time until the month resets and the RateLimit
    headers naming the cap; a ``warn`` cap is let through.
    """
    engine = get_meter_engine()
    if engine is None:
        return None
    return await enforce_quota(
        engine, org_account(org_id), meter, dimension, amount=amount, status=status
    )
