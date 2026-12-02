"""Plan caps, checked at the two places a helpdesk can outgrow its plan.

Both checks read one authority — the plan registry — and neither counts
anything itself:

- :func:`check_ticket_quota` asks metering, which counts the current month over
  the organization's whole account subtree. There is no month arithmetic here
  and no "tickets ever created" mistake to make: the quota was projected onto
  the meter account by ``set_plan`` with a monthly period, and metering decides.
- :func:`check_agent_seat_quota` asks the plan's agent seats (``Plan.seats``
  with ``seat_roles``) against the staff roster, because a seat is a fact about
  role grants that no meter records.

Enforcement follows the plan, not this module. A cap whose enforcement is
``WARN``, ``THROTTLE`` or ``SOFT`` is allowed past and surfaced; only ``REJECT``
denies. Changing which of those a plan uses is a one-line edit in
:mod:`services.hyperticket.plans` and takes effect without touching this file.

Usage:
    from services.hyperticket.middleware import check_agent_seat_quota

    await check_agent_seat_quota(org_id)   # raises HTTPException(429) at the cap
"""

from hyperdjango import HTTPException
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.orgs import seats_available

from .members import agent_count
from .metering import enforce_meter_quota
from .plans import (
    ATTACHMENT_BYTES,
    PLANS,
    STORAGE_METER,
    TICKETS_CREATED,
    TICKETS_METER,
)


async def check_ticket_quota(org_id: int) -> None:
    """Refuse a new ticket once the organization's monthly allowance is spent.

    Raises:
        QuotaExceeded: 429, with the reset time, when the plan's
            ``tickets_per_month`` cap is reached and its enforcement rejects.
    """
    decision = await enforce_meter_quota(org_id, TICKETS_METER, TICKETS_CREATED)
    if decision is not None and not decision.allowed:
        logger.warning(
            "Organization {org} is past its monthly ticket allowance ({rem} left)",
            org=org_id,
            rem=decision.remaining,
        )


async def check_agent_seat_quota(org_id: int) -> None:
    """Refuse another agent once the plan's seats are taken.

    The same count the organizations layer holds every seat-taking write to —
    active members holding a seat role (``Plan.seat_roles``, the agent role) —
    asked before the hiring form so the answer is a 429 with the reason.

    Raises:
        HTTPException: 429 when every agent seat is taken.
    """
    db = get_db()
    current = await agent_count(org_id, db=db)
    if not await seats_available(org_id, PLANS, current, db=db):
        raise HTTPException(
            429,
            "Agent seat limit reached. Upgrade the plan for more agent seats.",
        )


async def check_storage_quota(org_id: int, size_bytes: int) -> None:
    """Refuse an upload that would cross the organization's storage allowance.

    Checked with the upload's own size before the bytes are recorded, so the
    cap binds the upload that would cross it rather than the one after.

    Raises:
        QuotaExceeded: 413 when the plan's ``storage_bytes`` cap would be
            crossed and its enforcement rejects. 413 rather than 429: what is
            exhausted is room for this payload, not a request rate.
    """
    await enforce_meter_quota(
        org_id, STORAGE_METER, ATTACHMENT_BYTES, amount=float(size_bytes), status=413
    )
