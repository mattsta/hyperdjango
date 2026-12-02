"""
Organization-prefixed sequential ticket numbers: ACME-0001, ACME-0002, GLOBEX-0001.

The number is the organization's own series, drawn from the platform's
per-scope counter (``hyperdjango.sequences``): concurrent creates in one
organization each get a distinct number, and one organization's tickets never
advance another's.
"""

from hyperdjango.orgs import Organization
from hyperdjango.sequences import next_value

#: The counter scope of ticket numbers; the key is the organization id.
TICKET_NUMBER_SCOPE = "hyperticket.ticket_number"


async def next_ticket_number(tenant_id: int) -> str:
    """The next ticket number for an organization, e.g. ``"ACME-0042"``."""
    org = await Organization.objects.filter(id=tenant_id).first()
    prefix = (org.slug if org else "ORG").upper()
    number = await next_value(TICKET_NUMBER_SCOPE, tenant_id)
    return f"{prefix}-{number:04d}"
