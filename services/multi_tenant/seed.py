"""Multi-Tenant SaaS seed data.

Every membership, role grant, plan binding and meter account is written through
:class:`~hyperdjango.orgs.OrgService`, the single organization write authority
— so the seeded state is exactly the state the running application produces,
including the owner memberships, the per-organization roles and the meter
accounts usage rolls up into.

Under ``MULTI_TENANT_MEMBERSHIP_MODE=multi`` one extra account belongs to two
organizations at once, which is what the multi-membership shape exists to
demonstrate; under the default ``single`` shape that account is not created,
because the policy forbids the second membership.
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.metering import DimensionSpec, MeterEngine
from hyperdjango.orgs import (
    HTTP_REQUESTS_METER,
    MembershipMode,
    Organization,
    OrgService,
    ensure_org_roles,
    ensure_org_tables,
    org_context,
)
from hyperdjango.orgs.keys import OrgAPIKey
from services.multi_tenant.app import (
    PLANS,
    POLICY,
    Comment,
    Priority,
    Project,
    ProjectState,
    Task,
    TaskState,
)

# slug, display name, plan. Each gets an owner, a member and a billing account,
# named after the slug.
ORGS = [
    ("acme", "Acme Corp", "pro"),
    ("globex", "Globex Inc", "enterprise"),
    ("initech", "Initech LLC", "free"),
]

# The account that belongs to both seeded organizations under the multi shape.
ROAMER = "roamer"

PROJECTS_BY_ORG = frozendict(
    {
        "acme": [
            ("Website Redesign", "Complete overhaul of the company website"),
            ("API v2", "Next-generation REST API"),
            ("Mobile App", "iOS and Android mobile application"),
            ("Data Pipeline", "Real-time data processing pipeline"),
        ],
        "globex": [
            ("World Domination", "Strategic growth initiative"),
            ("Product Launch", "Q3 product launch campaign"),
            ("Security Audit", "Annual security assessment"),
        ],
        "initech": [
            ("TPS Reports", "Automate TPS report generation"),
            ("Office Migration", "Move to new office infrastructure"),
            ("Legacy System", "Maintain legacy billing system"),
        ],
    }
)

TASK_TEMPLATES = [
    ("Set up project structure", TaskState.TODO, Priority.HIGH),
    ("Design database schema", TaskState.TODO, Priority.HIGH),
    ("Implement authentication", TaskState.IN_PROGRESS, Priority.CRITICAL),
    ("Build REST API endpoints", TaskState.IN_PROGRESS, Priority.HIGH),
    ("Write unit tests", TaskState.TODO, Priority.NORMAL),
    ("Set up CI/CD pipeline", TaskState.TODO, Priority.NORMAL),
    ("Performance optimization", TaskState.TODO, Priority.LOW),
    ("Write documentation", TaskState.TODO, Priority.LOW),
    ("Code review", TaskState.IN_PROGRESS, Priority.NORMAL),
    ("Deploy to staging", TaskState.DONE, Priority.HIGH),
]


async def _user(checker: PermissionChecker, username: str, password: str) -> User:
    """The account called ``username``, created on first use."""
    existing = await User.objects.using(checker.db).filter(username=username).first()
    if existing is not None:
        return existing
    return await checker.create_user(
        username, password, email=f"{username}@example.test"
    )


async def run(db=None):
    """Seed organizations, members, projects, tasks and comments."""
    if db is None:
        db = get_db()

    # Everything the organization layer reads from. The running server creates
    # these at startup; a seed runs without one, so it creates them itself.
    await ensure_rbac_tables(db=db)
    await ensure_org_tables(db)
    await ensure_org_roles(db)
    engine = MeterEngine(db)
    await engine.ensure_tables()
    # The meter the plans' metered limits project onto. The installed metering
    # middleware declares it at server startup; a seed runs without a server,
    # and a quota cannot be set on a meter that does not exist yet.
    await engine.define_meter(
        HTTP_REQUESTS_METER,
        [DimensionSpec("requests", "counter", "requests", "sum")],
        description="Requests served, per organization account",
    )

    if await Organization.objects.using(db).count():
        logger.info("  Multi-tenant already seeded. Skipping.")
        return

    logger.info(
        "  Seeding multi-tenant data (membership={m})...", m=POLICY.membership.value
    )

    checker = PermissionChecker(db)
    service = OrgService(
        db,
        POLICY,
        registry=PLANS,
        engine=engine,
        api_key_model=OrgAPIKey,
    )

    # The operator account: a superuser belonging to no organization, which is
    # what the cross-organization routes are for.
    operator = await checker.ensure_admin_user()

    org_ids: dict[str, int] = {}
    member_ids: dict[str, int] = {}
    for slug, name, plan in ORGS:
        owner = await _user(checker, f"{slug}_admin", seed_password("admin"))
        # Signup is invite-only, so creation is privileged: the operator is the
        # staff actor, and ownership moves to the organization's own admin.
        org = await service.create_org(operator, slug, name, plan=plan)
        await service.add_member(operator, org, owner, roles=("owner",))
        await service.transfer_ownership(operator, org, owner)
        await service.remove_member(owner, org, operator)
        org_ids[slug] = org.id

        member = await _user(checker, f"{slug}_member", seed_password("member"))
        member_ids[slug] = member.id
        await service.add_member(owner, org, member, roles=("member",))
        # A billing-only account reads the organization but writes nothing.
        billing = await _user(checker, f"{slug}_billing", seed_password("billing"))
        await service.add_member(owner, org, billing, roles=("billing",))

    if POLICY.membership is MembershipMode.MULTI:
        roamer = await _user(checker, ROAMER, seed_password("roamer"))
        acme_owner = await User.objects.using(db).filter(username="acme_admin").first()
        globex_owner = (
            await User.objects.using(db).filter(username="globex_admin").first()
        )
        acme = await Organization.objects.using(db).filter(slug="acme").first()
        globex = await Organization.objects.using(db).filter(slug="globex").first()
        await service.add_member(acme_owner, acme, roamer, roles=("admin",))
        await service.add_member(globex_owner, globex, roamer, roles=("member",))
        logger.info("    {u} belongs to acme and globex", u=ROAMER)

    project_count = 0
    task_count = 0
    comment_count = 0
    for slug, projects in PROJECTS_BY_ORG.items():
        # Each organization's rows are written inside its context: the ORM
        # stamps the tenant on them, as it does for a request in that org.
        with org_context(org_ids[slug]):
            for proj_name, proj_desc in projects:
                proj = Project(
                    name=proj_name,
                    description=proj_desc,
                    state=ProjectState.ACTIVE,
                )
                await proj.save(db=db)
                project_count += 1

                num_tasks = min(len(TASK_TEMPLATES), 5 + (project_count % 3) * 2)
                for title, state, priority in TASK_TEMPLATES[:num_tasks]:
                    task = Task(
                        project_id=proj.id,
                        title=title,
                        state=state,
                        priority=priority,
                    )
                    await task.save(db=db)
                    task_count += 1
                    if task_count % 4 == 1:
                        # The author is the platform account, by id; the
                        # name every response shows is read through a join.
                        comment = Comment(
                            task_id=task.id,
                            author_id=member_ids[slug],
                            body=f"Picking up '{title}'.",
                        )
                        await comment.save(db=db)
                        comment_count += 1

    logger.info(
        "  Multi-tenant seeded: {o} organizations, {p} projects, {t} tasks, "
        "{c} comments",
        o=len(ORGS),
        p=project_count,
        t=task_count,
        c=comment_count,
    )
