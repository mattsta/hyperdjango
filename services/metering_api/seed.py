"""Seed data for the Metering API — three companies, one of them with a team.

Written entirely through :class:`~hyperdjango.orgs.OrgService`, the single
organization write authority, so the seeded state is the state the running
product produces: memberships, per-organization roles, the plan binding that
projects the token allowance onto the organization's meter account, and the
member accounts that usage rolls up through.

``acme`` (``free``) has two members, and that is the interesting one: Alice and
Bob share one 10,000-token allowance, so what one of them spends the other
cannot. ``bigcorp`` (``pro``) and ``initech`` (``enterprise``) have one member
each and exist so a plan change has somewhere to point.

Idempotent: a second run finds Alice and stops.

Usage:
    uv run hyper setup --app services.metering_api.app:app --drop \
        --seed services.metering_api.seed:run
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.metering_api.app import app, orgs

# slug, display name, plan, [(username, email, role), ...]
COMPANIES = (
    (
        "acme",
        "Acme Corp",
        "free",
        (
            ("alice", "free@example.com", "owner"),
            ("bob", "teammate@example.com", "member"),
        ),
    ),
    ("bigcorp", "BigCorp", "pro", (("paula", "pro@example.com", "owner"),)),
    (
        "initech",
        "Initech",
        "enterprise",
        (("ernie", "enterprise@example.com", "owner"),),
    ),
)


async def run(db=None) -> None:
    """Create the demonstration companies, or report they already exist.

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

    if await User.objects.filter(username="alice").first() is not None:
        logger.info("  metering_api: already seeded")
        return

    checker = PermissionChecker(db)
    await checker.ensure_tables()
    # The HyperAdmin panel account. Deliberately a member of nothing: an
    # operator who joined a company would get a meter account under it and
    # appear in its usage breakdown forever, which is exactly the kind of
    # phantom line a seed should not teach.
    operator = await checker.ensure_admin_user()

    for slug, name, plan, people in COMPANIES:
        # Signup is invitation-only, so creating an organization is
        # privileged: each company's owner is granted `organization.create`
        # and makes their own, and the rest join through them. The privilege
        # is a permission, never a boolean column.
        owner_name, owner_email, _ = people[0]
        owner = await checker.create_user(
            owner_name, seed_password(owner_name), email=owner_email
        )
        await checker.grant_user_perm(owner.id, "create", "organization")
        org = await orgs.create_org(owner, slug, name, plan=plan)
        for username, email, role in people[1:]:
            person = await checker.create_user(
                username, seed_password(username), email=email
            )
            # Adding an existing account asks for its consent unless an
            # operator does it; the seed is the operator provisioning.
            await orgs.add_member(operator, org, person, roles=(role,))

        # Minted by the write authority as the company's owner, with the
        # authorization and audit record a key minted over the API gets.
        _key, raw_key = await orgs.create_api_key(owner, org, name=f"{slug}-key")
        logger.info("  metering_api: {slug} key: {key}", slug=slug, key=raw_key)
        logger.info(
            "  metering_api: {slug} on the {plan!r} plan, {n} member(s)",
            slug=slug,
            plan=plan,
            n=len(people),
        )

    logger.success(
        "metering_api seeded — {n} organizations; acme's two members share one "
        "allowance. See the seed_password log lines for credentials.",
        n=len(COMPANIES),
    )
