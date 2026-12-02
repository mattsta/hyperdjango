"""An organization's HyperPager rows go when the organization does.

``TenantMixin.tenant_id`` carries no foreign key to the organization, so the
platform's purge deletes its own rows and sends ``org_purging`` INSIDE its
transaction for each application to delete its own (``orgs/signals.py``).
This receiver is HyperPager's: every table's rows are reached from four
roots — services (their keys, events, alerts and incidents cascade),
escalation policies (their levels and targets cascade), schedules (their
layers, members, handoffs, restrictions and overrides cascade), and teams
(their members cascade) — deleted in that order, then the rule sets
(drafts and versions, which name their scopes by id) — the order their RESTRICT
keys allow, on the purge's ``db``, so the organization and its rows go
together or not at all. A raise vetoes the purge, which is retried on the
next run.

Imported by ``app.py``, so the receiver is connected wherever the application
is — the server, the seed and the purge job alike.
"""

from hyperdjango.changefeed import delete_subjects
from hyperdjango.database import Database
from hyperdjango.deadlines import delete_tenant_deadlines
from hyperdjango.orgs import org_context
from hyperdjango.orgs.models import Organization
from hyperdjango.orgs.signals import org_purging
from hyperdjango.outcalls import delete_tenant_calls
from hyperdjango.webhooks import delete_owner_endpoints
from services.hyperpager import (
    catalog,
    escalation,
    feed,
    paging,
    schedules,
    status,
    ticketing,
)
from services.hyperpager.hooks import org_owner
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation import EscalationPolicy
from services.hyperpager.models.paging import PageRule, QuietHours
from services.hyperpager.models.rules import RuleDraft, RuleVersion
from services.hyperpager.models.schedules import Schedule
from services.hyperpager.models.status import StatusPage
from services.hyperpager.models.teams import Team
from services.hyperpager.models.ticketing import TicketIntegration
from services.hyperpager.rules import store as rules_store

#: The tables the purge deletes directly; every other HyperPager table goes
#: with one of these by a CASCADE foreign key — held by
#: tests/test_hyperpager_purge_reaches_every_table.py, so a new table that
#: reaches none of them fails until the purge takes it (row C28).
PURGED_TABLES: frozenset[str] = frozenset(
    model._meta.table
    for model in (
        PagerService,
        EscalationPolicy,
        Schedule,
        Team,
        TicketIntegration,
        StatusPage,
        PageRule,
        QuietHours,
        RuleDraft,
        RuleVersion,
    )
)


@org_purging.connect
async def purge_organization(
    sender: int, *, org_id: int, org: Organization, db: Database
) -> None:
    """Delete every HyperPager row of ``org_id`` on the purge's transaction."""
    with org_context(org_id) as tenant:
        # Services first: they name the policies (RESTRICT), whose targets
        # name the schedules and teams (RESTRICT).
        await catalog.delete_services(db=db)
        await escalation.delete_all(db=db)
        await schedules.delete_all(db=db)
        await catalog.delete_teams(db=db)
        # The helpdesk configuration names no root (its tickets cascade with
        # their incidents).
        await ticketing.remove(db=db)
        # Status pages: their components cascade with the services, the pages
        # themselves name no root.
        await status.delete_all(db=db)
        # Members' page rules and quiet hours name no root either.
        await paging.delete_all(db=db)
        # Rule sets name their scopes by id, with no foreign key: last.
        await rules_store.delete_all(db=db)
        # Its webhook endpoints (platform rows the organization owns), their
        # deliveries and attempts with them.
        await delete_owner_endpoints(org_owner(org_id), db=db)
        # Its runbook calls (platform rows placed in its tenant), their
        # attempts with them; its runbook actions went with its services.
        await delete_tenant_calls(tenant, db=db)
        # Its deadlines (escalation steps, timeouts, heartbeats, windows) and
        # what the change feed had yet to announce about it.
        await delete_tenant_deadlines(tenant, db=db)
        await delete_subjects(f"{feed.PREFIX}/{org_id}/", db=db)
