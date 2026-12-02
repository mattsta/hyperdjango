"""Background work over every tenant runs inside each tenant, one at a time.

What was wrong
--------------
Hyperticket's scheduled jobs — the SLA breach scan
(``services/hyperticket/tasks/sla.py``) and ticket auto-close
(``tasks/maintenance.py``) — queried ``TenantMixin`` models with no tenant
context. Under ``TENANT_STRICT`` (the default) such a read matches nothing, so
the jobs never acted on any organization's tickets; and the activity-log
rows they did try to create, naming a tenant with no context, are refused by
the ORM's writer rule. With strict tenancy off, the scan read every
organization's instances together and applied EVERY organization's escalation
rules to each breached ticket — one customer's rule re-assigning another
customer's ticket. There was no platform shape for "run this for each tenant",
so each service would have written its own loop.

What the fix is
---------------
``hyperdjango.tenancy.for_each_tenant(work, kind=...)`` pages the tenants of a
kind (keyset, over a registered ``TenantSource``: ``hyper_tenants`` for plain
tenants, ``hyper_organizations`` for organizations), skips the ones out of
service, and runs ``work`` inside each tenant's context; a tenant whose work
raises is logged, counted and returned in ``failures`` while the rest still
run. It refuses to start inside a tenant context. The hyperticket jobs run
through it.

What this proves
----------------
  * under ``TENANT_STRICT``, with no tenant active, the SLA scan breaches
    every organization's overdue instance, writes each breach's activity row
    in that organization, and escalates each ticket only by its own
    organization's rule;
  * auto-close closes every organization's stale resolved ticket and logs it
    in that organization — no activity row lands in another tenant;
  * the weekly activity purge removes the events past an organization's
    window from the platform trail and leaves every other organization's;
  * ``for_each_tenant`` pages across page boundaries, visits each in-service
    tenant exactly once inside its own context, isolates one tenant's failure
    from the others, skips a suspended tenant (and includes it on request),
    and refuses a sweep started inside a tenant, a kind with no source and an
    out-of-range page size.

Run: uv run hyper-test tenant_sweep
"""

# hyper-test: db_isolated

import asyncio
from datetime import UTC, datetime, timedelta

from hyperdjango.audit import ActivityEvent
from hyperdjango.database import Database, set_db
from hyperdjango.orgs import ORG_TENANT_TYPE, Organization, org_context
from hyperdjango.tenancy import (
    Tenant,
    TenantKind,
    TenantRef,
    TenantSweepError,
    ensure_tenant_table,
    for_each_tenant,
    get_tenant,
    suspend_tenant,
    tenant_context,
)
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    override_setting,
    run_main,
)
from services.hyperticket.models import (
    ActivityAction,
    EscalationRule,
    SLAInstance,
    SLAPolicy,
    Team,
    Ticket,
    TicketStateConfig,
)
from services.hyperticket.tasks.maintenance import (
    auto_close_resolved,
    cleanup_old_activity,
)
from services.hyperticket.tasks.sla import check_sla_breaches

DB_URL = isolated_database_url()


async def _org_ids() -> dict[str, int]:
    orgs = await Organization.objects.filter(slug__in=["acme", "globex"]).all()
    return {org.slug: org.id for org in orgs}


async def test_sla_scan(orgs: dict[str, int]) -> None:
    """Every organization's overdue instance breaches, logged and escalated at home."""
    past = datetime.now(UTC) - timedelta(hours=1)
    planted: dict[str, tuple[int, int, int]] = {}  # slug → (instance, ticket, team)
    for slug, org_id in orgs.items():
        with org_context(org_id):
            ticket = await Ticket.objects.order_by("id").first()
            policy = await SLAPolicy.objects.first()
            team = await Team.objects.order_by("id").first()
            await EscalationRule(
                tenant_id=org_id,
                name=f"sweep escalation {slug}",
                escalate_to_team_id=team.id,
            ).save()
            instance = SLAInstance(
                tenant_id=org_id,
                ticket_id=ticket.id,
                sla_policy_id=policy.id,
                first_response_target=past,
            )
            await instance.save()
            planted[slug] = (instance.id, ticket.id, team.id)

    breached = await check_sla_breaches()
    check("the scan reports every organization's breach", breached >= 2, breached)

    for slug, (instance_id, ticket_id, team_id) in planted.items():
        org_id = orgs[slug]
        with org_context(org_id):
            instance = await SLAInstance.objects.filter(id=instance_id).first()
            ticket = await Ticket.objects.filter(id=ticket_id).first()
        check(
            f"{slug}: its overdue instance is breached",
            instance is not None and instance.breached,
            instance,
        )
        logged = await ActivityEvent.objects.filter(
            verb=ActivityAction.SLA_BREACHED.value
        ).all()
        logged = [
            row for row in logged if row.detail == {"sla_instance_id": instance_id}
        ]
        check(
            f"{slug}: the breach is logged once, in {slug}, on its ticket",
            [(row.tenant_id, row.target.id) for row in logged] == [(org_id, ticket_id)],
            [(row.tenant_id, row.target_id) for row in logged],
        )
        check(
            f"{slug}: the ticket is escalated to its own organization's team",
            ticket is not None and ticket.team_id == team_id,
            None if ticket is None else ticket.team_id,
        )

    ticket_tenant = {ticket: orgs[slug] for slug, (_i, ticket, _t) in planted.items()}
    escalations = await ActivityEvent.objects.filter(
        verb=ActivityAction.ESCALATED.value,
        target_type="ticket",
        target_id__in=[str(ticket) for ticket in ticket_tenant],
    ).all()
    check(
        "every escalation row is in its ticket's organization",
        bool(escalations)
        and all(row.tenant_id == ticket_tenant[row.target.id] for row in escalations),
        [(row.tenant_id, row.target_id) for row in escalations],
    )


async def test_auto_close(orgs: dict[str, int]) -> None:
    """Every organization's stale resolved ticket closes, logged at home."""
    stale = datetime.now(UTC) - timedelta(days=30)
    planted: dict[str, int] = {}
    for slug, org_id in orgs.items():
        with org_context(org_id):
            solved = await TicketStateConfig.objects.filter(
                category="solved", is_terminal=False
            ).first()
            ticket = await Ticket.objects.order_by("-id").first()
            await Ticket.objects.filter(id=ticket.id).update(
                state_id=solved.id, updated_at=stale
            )
            planted[slug] = ticket.id

    closed = await auto_close_resolved(days_threshold=7)
    check("auto-close reports every organization's ticket", closed >= 2, closed)

    for slug, ticket_id in planted.items():
        org_id = orgs[slug]
        with org_context(org_id):
            ticket = await Ticket.objects.filter(id=ticket_id).first()
            state = await TicketStateConfig.objects.filter(id=ticket.state_id).first()
        check(
            f"{slug}: the stale resolved ticket is closed",
            state is not None and state.is_terminal,
            None if state is None else state.slug,
        )
        logged = await ActivityEvent.objects.filter(
            verb=ActivityAction.STATE_CHANGED.value,
            target_type="ticket",
            target_id=str(ticket_id),
        ).all()
        closes = [row for row in logged if row.detail.get("auto_close") is True]
        check(
            f"{slug}: the close is logged once, in {slug}",
            [row.tenant_id for row in closes] == [org_id],
            [(row.tenant_id, row.detail) for row in logged],
        )


async def test_sweep_primitive() -> None:
    """Paging, isolation, suspension and the refusals of ``for_each_tenant``."""
    await ensure_tenant_table()
    made: list[int] = []
    for slug in ("sweep-a", "sweep-b", "sweep-c", "sweep-d"):
        tenant = Tenant(name=slug, slug=slug)
        await tenant.save()
        made.append(tenant.id)
    a, b, c, d = made
    await suspend_tenant(d, reason="sweep test")

    seen: list[tuple[int, int | None, TenantKind | None]] = []

    async def work(ref: TenantRef) -> int:
        active = get_tenant()
        seen.append(
            (
                ref.tenant_id,
                None if active is None else active.tenant_id,
                None if active is None else active.kind,
            )
        )
        if ref.tenant_id == b:
            raise RuntimeError("tenant b's work fails")
        return ref.tenant_id * 10

    sweep = await for_each_tenant(work, kind=TenantKind.TENANT, page_size=1)
    ours = [entry for entry in seen if entry[0] in made]
    check(
        "each in-service tenant is visited once, in id order, inside its own context",
        ours == [(t, t, TenantKind.TENANT) for t in (a, b, c)],
        ours,
    )
    check(
        "the tenants after a failing one still ran and returned",
        {t: sweep.results.get(t) for t in (a, c)} == {a: a * 10, c: c * 10},
        sweep.results,
    )
    check(
        "the failing tenant is reported, not returned",
        b in sweep.failures and b not in sweep.results,
        sweep.failures,
    )
    check(
        "the suspended tenant is skipped",
        d not in sweep.results and d not in sweep.failures and sweep.skipped >= 1,
        (sweep.skipped, sweep.results),
    )
    check("no tenant is active after the sweep", get_tenant() is None, get_tenant())

    seen.clear()
    widened = await for_each_tenant(
        work, kind=TenantKind.TENANT, include_out_of_service=True
    )
    check(
        "include_out_of_service visits the suspended tenant too",
        d in widened.results,
        widened.results,
    )

    async def noop(ref: TenantRef) -> None:
        return None

    try:
        with tenant_context(a):
            await for_each_tenant(noop)
        refused_inside = False
    except TenantSweepError:
        refused_inside = True
    check("a sweep started inside a tenant is refused", refused_inside)

    try:
        await for_each_tenant(noop, kind=TenantKind.TEAM)
        refused_kind = False
    except TenantSweepError:
        refused_kind = True
    check("a kind with no registered source is refused", refused_kind)

    try:
        await for_each_tenant(noop, page_size=0)
        refused_size = False
    except ValueError:
        refused_size = True
    check("a page size of zero is refused", refused_size)

    org_sweep = await for_each_tenant(noop, kind=ORG_TENANT_TYPE)
    check(
        "an organization sweep visits every organization",
        {"acme", "globex"}.issubset(
            {
                org.slug
                for org in await Organization.objects.filter(
                    id__in=list(org_sweep.results)
                ).all()
            }
        ),
        org_sweep.results,
    )


async def test_activity_purge(db: Database, orgs: dict[str, int]) -> None:
    """The per-organization purge removes only expired events, in every org."""
    fresh = {
        slug: await ActivityEvent.objects.filter(tenant_id=org_id).count()
        for slug, org_id in orgs.items()
    }
    # Age acme's events past the window; globex's stay recent. The trail's
    # writer never backdates, so the test does it in SQL.
    await db.execute(
        "UPDATE hyper_activity_events SET created_at = NOW() - INTERVAL '90 days' "
        "WHERE tenant_id = $1",
        orgs["acme"],
    )
    removed = await cleanup_old_activity(retention_days=30)
    left = {
        slug: await ActivityEvent.objects.filter(tenant_id=org_id).count()
        for slug, org_id in orgs.items()
    }
    check(
        "the purge removes the expired organization's events and no others",
        fresh["acme"] > 0
        and removed == fresh["acme"]
        and left == {"acme": 0, "globex": fresh["globex"]},
        (fresh, removed, left),
    )


async def run_all() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        orgs = await _org_ids()
        check("the seed made both organizations", set(orgs) == {"acme", "globex"}, orgs)
        with override_setting("TENANT_STRICT", True):
            await test_sla_scan(orgs)
            await test_auto_close(orgs)
            await test_sweep_primitive()
            await test_activity_purge(db, orgs)
    finally:
        await db.disconnect()


def main() -> bool:
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    asyncio.run(run_all())
    return finish()


if __name__ == "__main__":
    run_main(main)
