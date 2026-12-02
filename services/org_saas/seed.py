"""Seed data for OrgSaaS — two organizations, three people, two plans.

Shaped by the same flag the application runs under, because the shape decides
what a seed can even express:

``multi``
    Three accounts, each with the personal organization the policy creates for
    them, plus Acme and Globex. Grace belongs to both — as an ``admin`` in Acme
    and a plain ``member`` in Globex — which is the whole point of the shape:
    one account, different rights in different places.

``single``
    The same three accounts, but Grace belongs to Acme alone and got there by
    invitation. Organization creation is privileged, so the two founders are
    staff.

Idempotent: a second run finds Ada and stops.

Usage:
    uv run hyper setup --app services.org_saas.app:app --drop \
        --seed services.org_saas.seed:run
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from hyperdjango.orgs import org_context
from services.org_saas.app import CONFIG, PLANS, app, orgs
from services.org_saas.models import Comment, Project, Task, TaskState

FOUNDER = "ada"
TEAMMATE = "grace"
NEIGHBOR = "linus"


async def run(db=None) -> None:
    """Create the demonstration tenancy, or report that it already exists.

    Inside the application's lifespan: the startup the server runs creates
    what a fresh deployment has (the pool, the organization tables and role
    templates, the API-key indexes, the meters), and the shutdown — the meter
    flusher writing what the seed buffered, the pools closing — runs when the
    seed returns or raises.
    """
    async with app.lifespan():
        await _seed(db)


async def _seed(db) -> None:
    if db is None:
        db = get_db()

    if await User.objects.filter(username=FOUNDER).first() is not None:
        logger.info("  org_saas: already seeded")
        return

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # The service mounts an admin panel over three models, and the panel needs
    # an account that can sign into it. Idempotent, and it resolves the password
    # from HYPER_ADMIN_PASSWORD (printing a generated one when unset), so no
    # credential is written here.
    operator = await checker.ensure_admin_user()

    # Under the organization-first shape creating an organization is a
    # privilege, and a privilege here is a permission — never a boolean column,
    # which would be a second authorization authority able to disagree with
    # this one. The two founders hold `organization.create`; Grace deliberately
    # does not, and reaches Acme only through an invitation.
    ada = await checker.create_user(
        FOUNDER, seed_password(FOUNDER), email="ada@example.test"
    )
    grace = await checker.create_user(
        TEAMMATE, seed_password(TEAMMATE), email="grace@example.test"
    )
    linus = await checker.create_user(
        NEIGHBOR, seed_password(NEIGHBOR), email="linus@example.test"
    )
    for founder in (ada, linus):
        await checker.grant_user_perm(founder.id, "create", "organization")

    acme = await orgs.create_org(ada, "acme", "Acme Inc")
    globex = await orgs.create_org(linus, "globex", "Globex Corp")
    logger.info("  org_saas: organizations acme, globex created")

    # Grace joins Acme by invitation in both shapes — the same code path a real
    # invitee walks, token and all.
    _invite, token = await orgs.invite(
        ada, acme, "grace@example.test", roles=("admin",)
    )
    await orgs.accept_invite(grace, token)
    logger.info("  org_saas: grace accepted an invitation to acme as admin")

    if not CONFIG.is_single:
        # Only the multi-membership shape can express a second membership, with
        # different roles in it. Adding an existing account asks for its
        # consent unless an operator does it, and a seed is the operator
        # provisioning the demonstration.
        await orgs.add_member(operator, globex, grace, roles=("member",))
        logger.info("  org_saas: grace also joined globex as member")

    # Acme buys seats and priority support; Globex stays on the default plan.
    await orgs.set_plan(ada, acme, "team")
    logger.info(
        "  org_saas: acme on the 'team' plan ({seats} seats), globex on {default}",
        seats=PLANS.get("team").seats,
        default=PLANS.default,
    )

    await _workspace(
        acme.id,
        ada.id,
        "Launch checklist",
        "Everything standing between us and the release.",
        [("Write the changelog", TaskState.DONE), ("Cut the tag", TaskState.DOING)],
        "Tag once the changelog reads cleanly.",
    )
    await _workspace(
        globex.id,
        linus.id,
        "Spline reticulation",
        "The other organization's work, invisible from Acme.",
        [("Reticulate splines", TaskState.TODO)],
        "Starting on this next week.",
    )
    logger.info("  org_saas: sample projects, tasks and comments created")

    logger.success(
        "org_saas seeded in the {shape} shape — log in as {founder}; see the "
        "seed_password log lines for credentials.",
        shape=CONFIG.membership,
        founder=FOUNDER,
    )


async def _workspace(
    org_id: int,
    author_id: int,
    project_name: str,
    summary: str,
    tasks: list[tuple[str, TaskState]],
    comment: str,
) -> None:
    """Fill one organization's workspace.

    Everything is written inside ``org_context``, which is how a background job
    or a seed states the organization it acts for — there is no other way to
    give a tenant-scoped row an owner, and no way to give it the wrong one.
    """
    with org_context(org_id):
        project = await Project.objects.create(
            name=project_name, summary=summary, created_by_user_id=author_id
        )
        first_task = None
        for title, state in tasks:
            task = await Task.objects.create(
                project_id=project.id, title=title, state=state
            )
            first_task = first_task or task
        await Comment.objects.create(
            task_id=first_task.id, author_user_id=author_id, body=comment
        )
