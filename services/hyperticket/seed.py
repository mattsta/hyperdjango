"""
HyperTicket — seed data for two helpdesks.

Creates, through the framework's own write paths rather than by inserting rows:

  - two organizations (Acme on the professional plan, Globex on enterprise),
    each created by its founder through ``OrgService``, which gives it the
    owner's membership, its role grants, its meter accounts and its subscription
  - staff as members with helpdesk roles, portal customers as members with the
    customer role, all admitted by invitation or by the organization's owner
  - default workflow configuration per organization
  - teams, tags, skills, an SLA policy and an escalation rule
  - sample tickets with comments and tags

Under the multi shape one contractor, Grace, staffs BOTH helpdesks — the same
account, a different role in each — which is the whole point of that shape and
what the isolation tests pin.

Idempotent: a second run finds Acme and stops.

Usage:
    uv run hyper setup --app services.hyperticket.app:app --drop \
        --seed services.hyperticket.seed:run
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.orgs import Organization, org_context

from .app import CONFIG, app, orgs
from .members import ensure_role_templates
from .models import (
    CUSTOMER_ROLE,
    ROLE_TEMPLATES,
    AgentRole,
    AgentSkill,
    AssignmentStrategy,
    AuthorType,
    Comment,
    EscalationRule,
    EscalationTrigger,
    MemberProfile,
    OrgSettings,
    PriorityConfig,
    SLAPolicy,
    StateCategory,
    StateTransition,
    Tag,
    Team,
    TeamMembership,
    TenantTheme,
    Ticket,
    TicketSource,
    TicketStateConfig,
    TicketTag,
    TicketTypeConfig,
)
from .plans import ENTERPRISE, PROFESSIONAL
from .services.ticket_numbers import next_ticket_number

# ---------------------------------------------------------------------------
# Default workflow configs (states, priorities, types)
# ---------------------------------------------------------------------------

_DEFAULT_STATES = [
    ("open", "Open", "#22c55e", StateCategory.OPEN, True, False, False, 0),
    (
        "in_progress",
        "In Progress",
        "#3b82f6",
        StateCategory.OPEN,
        False,
        False,
        False,
        1,
    ),
    (
        "waiting",
        "Waiting on Customer",
        "#f59e0b",
        StateCategory.PENDING,
        False,
        False,
        True,
        2,
    ),
    ("on_hold", "On Hold", "#6b7280", StateCategory.PENDING, False, False, True, 3),
    ("resolved", "Resolved", "#8b5cf6", StateCategory.SOLVED, False, False, False, 4),
    ("closed", "Closed", "#64748b", StateCategory.CLOSED, False, True, False, 5),
    ("reopened", "Reopened", "#ef4444", StateCategory.OPEN, False, False, False, 6),
]

_DEFAULT_PRIORITIES = [
    ("critical", "Critical", "#ef4444", "", 0.25, 0, False),
    ("high", "High", "#f59e0b", "", 0.5, 1, False),
    ("normal", "Normal", "#3b82f6", "", 1.0, 2, True),
    ("low", "Low", "#6b7280", "", 2.0, 3, False),
]

_DEFAULT_TYPES = [
    ("bug", "Bug", "#ef4444", "", "Something is broken"),
    ("feature", "Feature Request", "#8b5cf6", "", "Request for new functionality"),
    ("question", "Question", "#3b82f6", "", "General inquiry"),
    ("task", "Task", "#22c55e", "", "Internal task"),
    ("incident", "Incident", "#f97316", "", "Service outage or degradation"),
]

# Allowed transitions: (from_slug, to_slug, requires_role, requires_comment)
_DEFAULT_TRANSITIONS = [
    ("open", "in_progress", "agent", False),
    ("open", "waiting", "agent", False),
    ("open", "closed", "agent", True),
    ("in_progress", "waiting", "agent", False),
    ("in_progress", "on_hold", "agent", True),
    ("in_progress", "resolved", "agent", False),
    ("waiting", "in_progress", "agent", False),
    ("waiting", "resolved", "agent", False),
    ("on_hold", "in_progress", "agent", False),
    ("on_hold", "closed", "team_lead", True),
    ("resolved", "closed", "agent", False),
    ("resolved", "reopened", "agent", False),
    ("closed", "reopened", "agent", True),
    ("reopened", "in_progress", "agent", False),
    ("reopened", "closed", "agent", True),
]


async def _ensure_workflow_configs(tenant_id: int) -> dict[str, dict[str, int]]:
    """Create default states, priorities, types, and transitions for an org.

    Returns {"states": {slug: id}, "priorities": {slug: id}, "types": {slug: id}}.
    """
    state_ids: dict[str, int] = {}
    for (
        slug,
        label,
        color,
        category,
        is_default,
        is_terminal,
        pauses_sla,
        sort_order,
    ) in _DEFAULT_STATES:
        existing = await TicketStateConfig.objects.filter(slug=slug).first()
        if existing:
            state_ids[slug] = existing.id
            continue
        s = TicketStateConfig(
            tenant_id=tenant_id,
            slug=slug,
            label=label,
            color=color,
            category=category,
            is_default=is_default,
            is_terminal=is_terminal,
            pauses_sla=pauses_sla,
            sort_order=sort_order,
        )
        await s.save()
        state_ids[slug] = s.id

    # State transitions
    for from_slug, to_slug, role, req_comment in _DEFAULT_TRANSITIONS:
        from_id = state_ids.get(from_slug, 0)
        to_id = state_ids.get(to_slug, 0)
        if not from_id or not to_id:
            continue
        existing = await StateTransition.objects.filter(
            from_state_id=from_id, to_state_id=to_id
        ).first()
        if not existing:
            await StateTransition(
                tenant_id=tenant_id,
                from_state_id=from_id,
                to_state_id=to_id,
                requires_role=role,
                requires_comment=req_comment,
            ).save()

    priority_ids: dict[str, int] = {}
    for (
        slug,
        label,
        color,
        icon,
        multiplier,
        sort_order,
        is_default,
    ) in _DEFAULT_PRIORITIES:
        existing = await PriorityConfig.objects.filter(slug=slug).first()
        if existing:
            priority_ids[slug] = existing.id
            continue
        p = PriorityConfig(
            tenant_id=tenant_id,
            slug=slug,
            label=label,
            color=color,
            icon=icon,
            sla_multiplier=multiplier,
            sort_order=sort_order,
            is_default=is_default,
        )
        await p.save()
        priority_ids[slug] = p.id

    type_ids: dict[str, int] = {}
    for slug, label, color, icon, description in _DEFAULT_TYPES:
        existing = await TicketTypeConfig.objects.filter(slug=slug).first()
        if existing:
            type_ids[slug] = existing.id
            continue
        t = TicketTypeConfig(
            tenant_id=tenant_id,
            slug=slug,
            label=label,
            color=color,
            icon=icon,
            description=description,
        )
        await t.save()
        type_ids[slug] = t.id

    return {"states": state_ids, "priorities": priority_ids, "types": type_ids}


# ---------------------------------------------------------------------------
# The two helpdesks
# ---------------------------------------------------------------------------

# (email, display name, helpdesk role)
_ACME_STAFF = [
    ("admin@acme.com", "Admin", AgentRole.ADMIN),
    ("alice@acme.com", "Alice Chen", AgentRole.TEAM_LEAD),
    ("bob@acme.com", "Bob Wilson", AgentRole.AGENT),
    ("carol@acme.com", "Carol Davis", AgentRole.AGENT),
]

_GLOBEX_STAFF = [
    ("admin@globex.com", "Globex Admin", AgentRole.ADMIN),
    ("grace@globex.com", "Grace Lee", AgentRole.TEAM_LEAD),
    ("henry@globex.com", "Henry Brown", AgentRole.AGENT),
]

_ACME_CUSTOMERS = [
    ("cust1@example.com", "Dana White"),
    ("cust2@example.com", "Eve Johnson"),
    ("cust3@example.com", "Frank Miller"),
]

_GLOBEX_CUSTOMERS = [
    ("client1@partner.com", "Iris Park"),
    ("client2@partner.com", "Jack Thompson"),
]

_ACME_TEAMS = [
    ("Engineering", "engineering", "alice@acme.com"),
    ("Billing", "billing", "bob@acme.com"),
]

_GLOBEX_TEAMS = [
    ("Support", "support", "grace@globex.com"),
    ("Infrastructure", "infra", "henry@globex.com"),
]

_TAGS = [
    ("billing", "#f59e0b"),
    ("login", "#3b82f6"),
    ("performance", "#ef4444"),
    ("feature-request", "#8b5cf6"),
    ("documentation", "#22c55e"),
    ("mobile", "#06b6d4"),
    ("api", "#ec4899"),
    ("security", "#dc2626"),
]

_SKILL_TAGS = ["billing", "login", "performance", "api", "security"]

# (title, type slug, priority slug, state slug, source)
_TICKET_SPECS = [
    ("Cannot login to portal", "bug", "critical", "open", TicketSource.PORTAL),
    ("Feature: dark mode support", "feature", "normal", "open", TicketSource.WEB),
    (
        "Billing discrepancy on invoice #1234",
        "bug",
        "high",
        "in_progress",
        TicketSource.EMAIL,
    ),
    ("How to reset API key?", "question", "low", "resolved", TicketSource.API),
    (
        "Performance degradation on dashboard",
        "bug",
        "high",
        "waiting",
        TicketSource.WEB,
    ),
    ("Request: export to CSV", "feature", "normal", "open", TicketSource.PORTAL),
    (
        "Mobile app crashes on iOS 18",
        "bug",
        "critical",
        "in_progress",
        TicketSource.PORTAL,
    ),
    ("Integration with Slack", "feature", "normal", "open", TicketSource.WEB),
    (
        "Cannot attach files larger than 10MB",
        "bug",
        "normal",
        "open",
        TicketSource.EMAIL,
    ),
    (
        "SSO setup documentation unclear",
        "question",
        "low",
        "resolved",
        TicketSource.WEB,
    ),
]

_THEMES = frozendict(
    {
        "acme": ("Acme Corp", "#2563eb", "#16a34a"),
        "globex": ("Globex Inc", "#7c3aed", "#ea580c"),
    }
)

_TIMEZONES = frozendict({"acme": "America/New_York", "globex": "Europe/London"})


async def _account(checker: PermissionChecker, email: str, *, founder: bool) -> User:
    """An account for ``email``, created once and reused across organizations.

    The username IS the address, because that is what both sign-in forms ask
    for; one account can then staff two helpdesks under the multi shape without
    a second set of credentials.

    Founders are GRANTED ``organization.create``: creating an organization is
    a privilege under ``SignupMode.INVITE``, which is the policy this service
    runs, and a privilege here is a permission. A boolean column would be a
    second authorization authority able to disagree with the permission about
    the same account.

    The seed password is keyed on the address's local part, so an operator can
    set ``HYPER_SEED_PASSWORD_ALICE`` for one account the way the framework's
    seed helper intends — an environment variable cannot be named after a full
    address.
    """
    existing = await User.objects.filter(username=email).first()
    if existing is not None:
        return existing
    user = await checker.create_user(
        email,
        seed_password(email.split("@", 1)[0]),
        email=email,
    )
    if founder:
        await checker.grant_user_perm(user.id, "create", "organization")
    return user


async def _profile(org_id: int, user_id: int, display_name: str, **extra) -> None:
    """The helpdesk's own view of a member, inside one organization."""
    with org_context(org_id):
        await MemberProfile.objects.create(
            user_id=user_id, display_name=display_name, **extra
        )


async def _seed_org(
    checker: PermissionChecker,
    org_name: str,
    org_slug: str,
    plan: str,
    staff: list[tuple[str, str, AgentRole]],
    customers: list[tuple[str, str]],
    teams: list[tuple[str, str, str]],
    ticket_count: int,
) -> Organization:
    """Create one helpdesk: the organization, its people, and its content.

    Every membership goes through ``OrgService``. Nothing here writes a
    membership row, a role grant, a meter account or a subscription directly —
    which is exactly why the seed cannot drift from what the running
    application enforces.
    """
    founder_email, founder_name, founder_role = staff[0]
    founder = await _account(checker, founder_email, founder=True)

    org = await orgs.create_org(founder, org_slug, org_name, plan=plan)
    tenant_id = org.id
    logger.info("  organization: {name} (id={id})", name=org_name, id=tenant_id)

    # The founder owns the organization; they also work in it, so they hold the
    # helpdesk roles their level implies alongside the owner role.
    await orgs.set_roles(
        founder, org, founder, ("owner", *ROLE_TEMPLATES[founder_role])
    )
    await _profile(tenant_id, founder.id, founder_name)

    user_ids: dict[str, int] = {founder_email: founder.id}
    for email, display_name, role in staff[1:]:
        member = await _account(checker, email, founder=False)
        await orgs.add_member(founder, org, member, roles=ROLE_TEMPLATES[role])
        await _profile(tenant_id, member.id, display_name)
        user_ids[email] = member.id
    logger.info("    {n} staff", n=len(user_ids))

    customer_ids: dict[str, int] = {}
    for email, display_name in customers:
        member = await _account(checker, email, founder=False)
        await orgs.add_member(founder, org, member, roles=(CUSTOMER_ROLE,))
        await _profile(tenant_id, member.id, display_name, is_verified=True)
        customer_ids[email] = member.id
    logger.info("    {n} portal customers", n=len(customer_ids))

    with org_context(tenant_id):
        wf = await _ensure_workflow_configs(tenant_id)
        logger.info(
            "    {s} states, {p} priorities, {t} types",
            s=len(wf["states"]),
            p=len(wf["priorities"]),
            t=len(wf["types"]),
        )

        await OrgSettings(
            tenant_id=tenant_id,
            timezone=_TIMEZONES.get(org_slug, "UTC"),
            auto_assignment_strategy=AssignmentStrategy.ROUND_ROBIN,
        ).save()

        company, primary, accent = _THEMES[org_slug]
        await TenantTheme(
            tenant_id=tenant_id,
            company_name_display=company,
            primary_color=primary,
            accent_color=accent,
        ).save()

        team_ids: dict[str, int] = {}
        for name, slug, lead_email in teams:
            lead_id = user_ids.get(lead_email, 0)
            team = Team(
                tenant_id=tenant_id,
                name=name,
                slug=slug,
                lead_user_id=lead_id,
            )
            await team.save()
            team_ids[slug] = team.id
            if lead_id:
                await TeamMembership(
                    tenant_id=tenant_id,
                    team_id=team.id,
                    user_id=lead_id,
                    is_primary=True,
                ).save()
        logger.info("    {n} teams", n=len(team_ids))

        tag_ids: dict[str, int] = {}
        for tag_name, color in _TAGS:
            tag = Tag(tenant_id=tenant_id, name=tag_name, color=color)
            await tag.save()
            tag_ids[tag_name] = tag.id

        for i, uid in enumerate(user_ids.values()):
            for j in range(3):
                await AgentSkill(
                    tenant_id=tenant_id,
                    user_id=uid,
                    skill_tag=_SKILL_TAGS[(i + j) % len(_SKILL_TAGS)],
                    proficiency=3 + (j % 3),
                ).save()

        sla = SLAPolicy(
            tenant_id=tenant_id,
            name="Standard SLA",
            description="Default SLA policy for all tickets",
            is_default=True,
        )
        await sla.save()

        await EscalationRule(
            tenant_id=tenant_id,
            name="Response breach → Team lead",
            trigger_type=EscalationTrigger.RESPONSE_BREACH,
            notify_team_lead=True,
        ).save()

        await _seed_tickets(
            tenant_id,
            wf,
            sla.id,
            list(user_ids.values()),
            list(customer_ids.values()),
            list(team_ids.values()),
            ticket_count,
        )

    return org


async def _seed_tickets(
    tenant_id: int,
    wf: dict[str, dict[str, int]],
    sla_policy_id: int,
    staff_ids: list[int],
    customer_ids: list[int],
    team_ids: list[int],
    ticket_count: int,
) -> None:
    """Sample tickets with a customer comment and a tag on each."""
    tag_ids = [t.id for t in await Tag.objects.order_by("id").all()]
    count = min(ticket_count, len(_TICKET_SPECS))

    for i in range(count):
        title, type_slug, priority_slug, state_slug, source = _TICKET_SPECS[i]
        cust_id = customer_ids[i % len(customer_ids)]
        ticket = Ticket(
            tenant_id=tenant_id,
            # Drawn from the organization's series, the same one every
            # later create continues.
            ticket_number=await next_ticket_number(tenant_id),
            title=title,
            description=f"Detailed description for: {title}",
            state_id=wf["states"][state_slug],
            priority_id=wf["priorities"][priority_slug],
            ticket_type_id=wf["types"][type_slug],
            assignee_id=staff_ids[i % len(staff_ids)] if i % 3 != 0 else 0,
            team_id=team_ids[i % len(team_ids)] if team_ids else 0,
            customer_id=cust_id,
            source=source,
            sla_policy_id=sla_policy_id,
        )
        await ticket.save()

        await Comment(
            tenant_id=tenant_id,
            ticket_id=ticket.id,
            author_type=AuthorType.CUSTOMER,
            author_id=cust_id,
            body=f"I need help with: {title}",
        ).save()

        if tag_ids:
            await TicketTag(
                tenant_id=tenant_id,
                ticket_id=ticket.id,
                tag_id=tag_ids[i % len(tag_ids)],
            ).save()

    logger.info("    {n} tickets with comments and tags", n=count)


async def run(db=None) -> None:
    """Seed the demonstration helpdesks, or report that they already exist.

    Inside the application's lifespan: the startup the server runs creates
    what a fresh deployment has (the pool, the organization tables and role
    templates, the API-key indexes, the meters), and the shutdown — the meter
    flusher writing what the seed buffered, the pools closing — runs when the
    seed returns or raises.
    """
    async with app.lifespan():
        await _seed(db)


async def _seed(db) -> None:
    logger.info("\nSeeding HyperTicket data...")

    if db is None:
        db = get_db()

    await ensure_rbac_tables(db=db)
    await ensure_role_templates(db)
    checker = PermissionChecker(db)

    if await Organization.objects.filter(slug="acme").first() is not None:
        logger.info("  already seeded — skipping")
        return

    acme = await _seed_org(
        checker,
        org_name="Acme Corp",
        org_slug="acme",
        plan=PROFESSIONAL,
        staff=_ACME_STAFF,
        customers=_ACME_CUSTOMERS,
        teams=_ACME_TEAMS,
        ticket_count=10,
    )
    globex = await _seed_org(
        checker,
        org_name="Globex Inc",
        org_slug="globex",
        plan=ENTERPRISE,
        staff=_GLOBEX_STAFF,
        customers=_GLOBEX_CUSTOMERS,
        teams=_GLOBEX_TEAMS,
        ticket_count=8,
    )

    if CONFIG.is_multi:
        # The contractor: one account staffing two helpdesks, with a DIFFERENT
        # standing in each — a plain agent at Acme, a team lead at Globex. Only
        # the multi shape can express this; under the organization-first default
        # the second membership is refused by policy, which is the point of
        # having a shape at all. What the roles differing buys is the sharper
        # claim: the same account is admitted to a team-lead route in one
        # organization and refused it in the other, with no code aware of it.
        bob = await User.objects.filter(username="bob@acme.com").first()
        globex_founder = await User.objects.filter(username=_GLOBEX_STAFF[0][0]).first()
        await orgs.add_member(
            globex_founder, globex, bob, roles=ROLE_TEMPLATES[AgentRole.TEAM_LEAD]
        )
        await _profile(globex.id, bob.id, "Bob Wilson (contract)")
        logger.info("  bob@acme.com also staffs globex, there as a team lead")

    await checker.ensure_admin_user()
    logger.info("    hyper_users: admin ensured for the HyperAdmin panel")

    logger.success(
        "HyperTicket seeded in the {shape} shape: acme (id={a}) and globex "
        "(id={g}); see the seed_password log lines for credentials.",
        shape=CONFIG.membership,
        a=acme.id,
        g=globex.id,
    )
