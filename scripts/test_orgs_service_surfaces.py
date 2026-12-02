# hyper-test: db_isolated
"""Three service surfaces a caller could not reach, and the statuses they answer.

``check_limit`` was documented as ``OrgService.check_limit(org, feature,
current)`` and shipped as a module function taking a registry the service
already holds, so every caller threaded its plans through by hand.

``Organization.settings`` shipped as a JSONB column advertised in the guide and
had no reader and no writer anywhere — in the package, the routes, the admin or
any service. The only way to put a value in it was to write the framework's own
table directly, which is the bypass the layer forbids.

And two refusals answered the wrong thing. ``SeatLimitError`` and
``InviteError`` were both unregistered, so both inherited ``OrgPolicyError``'s
409: a plan running out of seats, an expired invitation and a slug collision
were one status, and nothing downstream could tell "upgrade your plan" from
"ask for a new invite" without matching on the detail string.

What this proves, against a real database:

- ``OrgService.check_limit`` answers ``(allowed, remaining, enforcement)``
  without being handed a registry, for a cap under, at and absent from the plan;
- ``update_settings`` merges rather than replacing, removes a key given None,
  refuses a non-member, and announces each change with the keys that moved;
- a seat refusal answers 402 and the three invitation causes answer 400, 410
  and 403, each keeping its own detail.

Reverting any of the three fails its own checks.

Run: uv run hyper-test orgs_service_surfaces
"""

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import _resolve_status
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import Organization, drop_org_tables, ensure_org_tables
from hyperdjango.orgs.plans import Enforcement, Limit, Plan, PlanRegistry
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    InviteConsumedError,
    InviteError,
    InviteRecipientError,
    OrgAuthorizationError,
    OrgService,
    SeatLimitError,
    ensure_org_roles,
)
from hyperdjango.orgs.signals import org_changed
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(membership=MembershipMode.MULTI, signup=SignupMode.OPEN)

PLANS = PlanRegistry()
PLANS.register(
    Plan(
        name="free",
        seats=2,
        entitlements=frozenset({"api"}),
        limits=(Limit("projects", 3, enforcement=Enforcement.REJECT),),
    ),
    default=True,
)

_counter = 0


def unique(prefix: str) -> str:
    global _counter
    _counter += 1
    return f"{prefix}{_counter}"


async def make_user(username: str) -> User:
    return await User.objects.create(
        username=username,
        email=f"{username}@example.test",
        password_hash="x",
    )


async def test_check_limit_is_a_service_method(
    db: Database, service: OrgService
) -> None:
    """The service holds the registry, so no caller should have to pass one."""
    owner = await make_user(unique("limitowner"))
    org = await service.create_org(owner, unique("limitorg"), "Limit Org")

    allowed, remaining, enforcement = await service.check_limit(org, "projects", 1)
    check(
        "headroom under the cap allows",
        allowed and remaining == 2.0 and enforcement is Enforcement.REJECT,
        f"{allowed} {remaining} {enforcement}",
    )
    allowed, remaining, _ = await service.check_limit(org, "projects", 3)
    check("at the cap a REJECT limit refuses", not allowed and remaining == 0.0)
    allowed, remaining, _ = await service.check_limit(org, "unknown_feature", 99)
    check(
        "a feature the plan does not cap is uncapped",
        allowed and remaining == float("inf"),
    )


async def test_settings_have_a_verb(db: Database, service: OrgService) -> None:
    """A JSONB column with no reader and no writer now has both."""
    owner = await make_user(unique("setowner"))
    org = await service.create_org(owner, unique("setorg"), "Settings Org")

    announced: list[dict[str, object]] = []

    async def receiver(sender, **kwargs):
        if kwargs.get("action") == "settings_changed":
            announced.append(kwargs)

    org_changed.connect(receiver, dispatch_uid="service-surfaces-settings")
    try:
        record = await service.update_settings(
            owner, org, {"locale": "fr", "retention_days": 30}
        )
        check(
            "the patch is stored",
            record.settings == {"locale": "fr", "retention_days": 30},
            str(record.settings),
        )

        record = await service.update_settings(owner, org, {"locale": "de"})
        check(
            "a second write merges rather than replacing",
            record.settings == {"locale": "de", "retention_days": 30},
            str(record.settings),
        )

        record = await service.update_settings(owner, org, {"retention_days": None})
        check(
            "a None value removes the key",
            record.settings == {"locale": "de"},
            str(record.settings),
        )

        reread = await Organization.objects.using(db).filter(id=org.id).first()
        check(
            "the column holds what the service returned",
            reread.settings == {"locale": "de"},
            str(reread.settings),
        )
        check(
            "each change is announced with the keys that moved",
            len(announced) == 3 and announced[-1]["keys"] == ["retention_days"],
            str(announced[-1] if announced else None),
        )
    finally:
        org_changed.disconnect(dispatch_uid="service-surfaces-settings")

    stranger = await make_user(unique("setstranger"))
    refused = None
    try:
        await service.update_settings(stranger, org, {"locale": "es"})
    except OrgAuthorizationError as exc:
        refused = str(exc)
    check("a non-member may not write settings", refused is not None, str(refused))


def test_each_refusal_answers_its_own_status() -> None:
    """409 for all of them told a client nothing it could act on."""
    cases = (
        (SeatLimitError("the plan allows 5 seats; 5 are in use"), 402),
        (InviteError("invitation token is not valid."), 400),
        (InviteConsumedError("invitation has expired."), 410),
        (InviteRecipientError("issued to a different email address."), 403),
    )
    for exc, expected in cases:
        resolved = _resolve_status(exc)
        status, detail = resolved[0], resolved[1]
        check(
            f"{type(exc).__name__} answers {expected}",
            status == expected,
            f"got {status}",
        )
        check(
            f"{type(exc).__name__} keeps its own detail",
            detail == str(exc),
            detail,
        )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    engine = MeterEngine(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)

        service = OrgService(db, POLICY, registry=PLANS, engine=engine)

        print("\n── the service surfaces ──")
        await test_check_limit_is_a_service_method(db, service)
        await test_settings_have_a_verb(db, service)

        print("\n── the refusal statuses ──")
        test_each_refusal_answers_its_own_status()
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
