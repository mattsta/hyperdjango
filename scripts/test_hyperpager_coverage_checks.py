#!/usr/bin/env python3
# hyper-test: db_isolated
"""HyperPager's readiness doctor checks (plan row A8), against the seeded
service, through the real writers:

* ``coverage``: the seeded, published schedule an escalation targets covers
  the coming week (PASS); a draft schedule a policy targets, whose only layer
  is then ended, is named with its first gap (WARN);
* ``unreachable_people``: with no contact method verified, the people an
  escalation can page are named (WARN); once each verifies one (a code sent
  through a channel and confirmed), PASS;
* ``zone_database``: reading only the ``tzdata`` package (``TZPATH`` empty)
  names it and its release (PASS); with the host's ``TZPATH`` the verdict is
  WARN exactly when the system database's release differs from the
  package's.

Peak RSS: 470 MB measured (the application; a few rows).
"""

import asyncio
import zoneinfo
from datetime import timedelta

import tzdata

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.doctor import CheckStatus, DoctorContext
from hyperdjango.messaging import (
    add_contact,
    confirm_verification,
    register_channel,
    start_verification,
)
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    await_until,
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.fake_channel import FakeChannel
from services.hyperpager import escalation, schedules
from services.hyperpager.app import app, orgs
from services.hyperpager.coverage_checks import (
    coverage_reading,
    unreachable_people_reading,
    zone_database,
    zone_database_check,
)
from services.hyperpager.models import TargetKind
from services.hyperpager.reachability import Target
from services.hyperpager.seed import HANDOFF, ZONE

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

FAKE = FakeChannel(name="fake")
WAIT = 30.0


async def gapped_schedule(acme: Organization, maya: User, tom: User) -> str:
    """A draft schedule a policy targets, its only layer then ended: a gap."""
    db = app.db
    with org_context(acme.id):
        schedule = await schedules.create_schedule(
            name="Readiness gapped", zone=ZONE, db=db
        )
        await schedules.put_layer(
            schedule.id,
            0,
            schedules.LayerSpec(
                zone=ZONE,
                start_date=(utc_now() - timedelta(days=7)).date(),
                handoff_minutes=(HANDOFF,),
                member_user_ids=(tom.id,),
            ),
            orgs=orgs,
            by=maya.id,
            db=db,
        )
        await escalation.create_policy(
            escalation.PolicySpec(
                name="Readiness gapped first",
                levels=(
                    escalation.LevelSpec(
                        15, (Target(TargetKind.SCHEDULE, schedule.id),)
                    ),
                ),
                fallback=(Target(TargetKind.USER, maya.id),),
            ),
            orgs=orgs,
            by=Actor(maya.id, ActorVia.SESSION),
            db=db,
        )
        await schedules.end_layer(schedule.id, 0, by=maya.id, db=db)
    return schedule.name


async def verify_everyone(db) -> None:
    """Every account adds a contact method and confirms the code it was sent."""
    register_channel(FAKE)
    for user in await User.objects.using(db).all():
        address = f"+{user.username}-readiness"
        contact = await add_contact(user.id, "fake", address, db=db)
        await start_verification(contact.id, db=db)
        await await_until(
            lambda a=address: FAKE.sent_to(a), WAIT, desc=f"code to {address}"
        )
        code = FAKE.sent_to(address)[-1].body.split(" is ")[1][:6]
        assert await confirm_verification(contact.id, code, db=db)


def zone_checks() -> None:
    original = zoneinfo.TZPATH
    try:
        zoneinfo.reset_tzpath(to=[])
        packaged = zone_database()
        packaged_check = zone_database_check(DoctorContext())[0]
    finally:
        zoneinfo.reset_tzpath(to=list(original))
    check(
        "zone_database: with TZPATH empty, the tzdata package and its release (PASS)",
        packaged.source == "tzdata package"
        and packaged.version == tzdata.IANA_VERSION
        and packaged_check.status is CheckStatus.PASS,
        repr((packaged, packaged_check)),
    )
    host = zone_database()
    verdict = zone_database_check(DoctorContext())[0]
    differs = bool(host.version) and host.version.split("-")[0] != tzdata.IANA_VERSION
    check(
        "…with the host's TZPATH: WARN exactly when the system release differs "
        "from the package's",
        verdict.status is (CheckStatus.WARN if differs else CheckStatus.PASS),
        repr((host, verdict.status, verdict.message)),
    )


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        tom = await User.objects.filter(username="tom").first()
        assert acme is not None and maya is not None and tom is not None

        seeded = await coverage_reading(db)
        check(
            "coverage: the seeded published schedule covers the coming week (PASS)",
            seeded.status is CheckStatus.PASS,
            seeded.message,
        )
        name = await gapped_schedule(acme, maya, tom)
        gapped = await coverage_reading(db)
        check(
            "coverage: a targeted schedule left with a gap is named with it (WARN)",
            gapped.status is CheckStatus.WARN and repr(name) in gapped.message,
            gapped.message,
        )

        unverified = await unreachable_people_reading(db)
        check(
            "unreachable_people: with no verified contact method, the people an "
            "escalation pages are named (WARN)",
            unverified.status is CheckStatus.WARN
            and "maya" in unverified.message
            and "tom" in unverified.message,
            unverified.message,
        )
        await verify_everyone(db)
        verified = await unreachable_people_reading(db)
        check(
            "…once each verifies a contact method, PASS",
            verified.status is CheckStatus.PASS,
            verified.message,
        )
    zone_checks()


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
