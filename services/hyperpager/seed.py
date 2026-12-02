"""Seed data for HyperPager — one operations team in one organization.

Three responders: Maya leads the team and owns the Acme organization, Tom and
Ines join it — Tom by invitation, the path a real teammate walks, and Ines
added by the operator, the path an administrator provisioning a team walks.
Acme is on the ``team`` plan.

Inside Acme: the Operations team, two services it is paged about, and the
"Operations primary" schedule — a weekly rotation of the three (handoff Monday
09:00 New York time), a business-hours layer on top that puts Maya on call
weekdays 09:00–17:00, and one override in which Ines covers an evening. It
is published with a four-week coverage requirement, so a later edit that
leaves a gap is refused.
Every schedule row is written through :mod:`services.hyperpager.schedules`,
the tables' one writer, which refuses anyone who is not an active member —
the seed walks the same checks a request does.

Idempotent: a second run finds Maya and stops.

Usage:
    uv run hyper setup --app services.hyperpager.app:app --drop \
        --seed services.hyperpager.seed:run
"""

from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.civil import local_reading, zone_info
from hyperdjango.clock import utc_now
from hyperdjango.database import Database, get_db
from hyperdjango.logging import logger
from hyperdjango.orgs import org_context
from services.hyperpager import catalog, escalation, schedules
from services.hyperpager.app import app, orgs
from services.hyperpager.models import (
    TargetKind,
    TeamRole,
)
from services.hyperpager.reachability import Target
from services.hyperpager.schedules import LayerSpec

LEAD = "maya"
RESPONDER = "tom"
SECOND_RESPONDER = "ines"
ORG_SLUG = "acme"
ZONE = "America/New_York"
HANDOFF = 9 * 60
"""Monday 09:00 local: the weekly rotation's handoff, in minutes of the day."""
PUBLISHED_DAYS = 28
"""The primary schedule must cover every instant of the next four weeks."""
BUSINESS_HOURS = tuple((day * 1440 + 9 * 60, day * 1440 + 17 * 60) for day in range(5))
"""Monday to Friday, 09:00–17:00 local, as minutes of the week."""


async def run(db: Database = None) -> None:
    """Create the demonstration team, or report that it already exists.

    Inside the application's lifespan: the startup the server runs creates
    what a fresh deployment has (the pool, the organization tables and role
    templates, the API-key indexes, the meters), and the shutdown runs when
    the seed returns or raises.
    """
    async with app.lifespan():
        await _seed(db)


async def _seed(db: Database) -> None:
    if db is None:
        db = get_db()

    if await User.objects.filter(username=LEAD).first() is not None:
        logger.info("  hyperpager: already seeded")
        return

    checker = PermissionChecker(db)
    await checker.ensure_tables()

    # The admin panel needs an account that can sign into it. Idempotent, and
    # the password resolves from HYPER_ADMIN_PASSWORD (a generated one is
    # printed when unset), so no credential is written here.
    operator = await checker.ensure_admin_user()

    maya = await checker.create_user(
        LEAD, seed_password(LEAD), email="maya@example.test"
    )
    tom = await checker.create_user(
        RESPONDER, seed_password(RESPONDER), email="tom@example.test"
    )
    ines = await checker.create_user(
        SECOND_RESPONDER,
        seed_password(SECOND_RESPONDER),
        email="ines@example.test",
    )

    acme = await orgs.create_org(maya, ORG_SLUG, "Acme Operations")
    _invite, token = await orgs.invite(
        maya, acme, "tom@example.test", roles=("member",)
    )
    await orgs.accept_invite(tom, token)
    await orgs.add_member(operator, acme, ines, roles=("member",))
    await orgs.set_plan(maya, acme, "team")
    logger.info("  hyperpager: acme created on the team plan; tom and ines joined")

    with org_context(acme.id):
        await _operations(db, operator.id, maya.id, tom.id, ines.id)
    logger.info(
        "  hyperpager: operations team, two services and the primary schedule "
        "(weekly rotation, business-hours layer, one override) created"
    )

    logger.success(
        "hyperpager seeded — log in as {lead}; see the seed_password log lines "
        "for credentials.",
        lead=LEAD,
    )


async def _operations(
    db: Database, operator_id: int, maya: int, tom: int, ines: int
) -> None:
    """Acme's team, services and schedule, inside Acme's organization context."""
    team = await catalog.create_team(
        "Operations", description="The people paged for Acme's systems.", db=db
    )
    for user_id, role in (
        (maya, TeamRole.MANAGER),
        (tom, TeamRole.MEMBER),
        (ines, TeamRole.MEMBER),
    ):
        await catalog.add_team_member(team.id, user_id, role=role, db=db)
    services = [
        await catalog.create_service(
            name, description=description, team_id=team.id, db=db
        )
        for name, description in (
            ("Payments API", "Card authorisation and settlement."),
            ("Primary database", "The PostgreSQL cluster every service writes to."),
        )
    ]

    schedule = await schedules.create_schedule(
        name="Operations primary", zone=ZONE, team_id=team.id, db=db
    )
    today = local_reading(utc_now(), zone_info(ZONE)).date()
    # The Monday of the previous week: the rotation's first handoff is always
    # behind us, so the published schedule covers every instant from now on.
    monday = today - timedelta(days=today.weekday() + 7)
    await schedules.put_layer(
        schedule.id,
        0,
        LayerSpec(
            name="Weekly rotation",
            zone=ZONE,
            start_date=monday,
            handoff_minutes=(HANDOFF,),
            member_user_ids=(maya, tom, ines),
            boundaries_per_turn=7,
        ),
        orgs=orgs,
        by=operator_id,
        db=db,
    )
    await schedules.put_layer(
        schedule.id,
        1,
        LayerSpec(
            name="Business-hours lead",
            zone=ZONE,
            start_date=monday,
            handoff_minutes=(HANDOFF,),
            member_user_ids=(maya,),
            restrictions=BUSINESS_HOURS,
        ),
        orgs=orgs,
        by=operator_id,
        db=db,
    )
    evening = utc_now() + timedelta(days=1)
    await schedules.add_override(
        schedule.id,
        ines,
        valid_from=evening,
        valid_until=evening + timedelta(hours=4),
        orgs=orgs,
        by=operator_id,
        db=db,
    )
    await schedules.publish(schedule.id, PUBLISHED_DAYS, db=db)

    # Page whoever is on call; after 15 minutes the whole team; twice round,
    # then the team's manager.
    seeding = Actor(operator_id, ActorVia.SYSTEM)
    policy = await escalation.create_policy(
        escalation.PolicySpec(
            name="Operations default",
            description="On call first, then the Operations team.",
            repeat_count=1,
            levels=(
                escalation.LevelSpec(15, (Target(TargetKind.SCHEDULE, schedule.id),)),
                escalation.LevelSpec(15, (Target(TargetKind.TEAM, team.id),)),
            ),
            fallback=(Target(TargetKind.USER, maya),),
        ),
        orgs=orgs,
        by=seeding,
        db=db,
    )
    for service in services:
        await escalation.assign_policy(service.id, policy.id, by=seeding, db=db)
