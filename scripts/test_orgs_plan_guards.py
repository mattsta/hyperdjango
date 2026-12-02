# hyper-test: db_isolated
"""A plan reaches a route: Require.entitlement and Require.seat_available.

The layer designed five guard requirements and shipped three. The two that
never arrived were exactly the pair that binds a plan to a request — the only
verb ``Plan.entitlements`` had, and the seat check for the routes that grow a
team. Two services filled the hole with the same helper copied into both, and
called it from inside the handler body, which is the per-service duplication
the layer exists to remove.

Where it was refused mattered as much as that it was refused. A denial raised
on the guard path is counted in ``hyperdjango_guard_denials_total``, written to
the security log and logged as a denial; a ``raise HTTPException(403)`` three
lines into a handler is none of those, so an operator asking "how many requests
did plan limits refuse this hour" had nothing to read.

What this proves, against a real database and the real guard evaluator:

- both requirements are attached to ``Require``;
- ``entitlement`` denies on a plan that does not grant the feature, allows on
  one that does, and follows an upgrade;
- a warm entitlement check runs ZERO queries, and a cold one runs exactly one;
- ``seat_available`` reads the live active-member count, refuses at the plan's
  last seat and allows again on a bigger plan;
- an entitlement denial moves the guard denial counter and writes a security-log
  row naming the requirement.

Reverting the registration leaves ``Require.entitlement`` missing and the file
fails at its first check.

Run: uv run hyper-test orgs_plan_guards
"""

import asyncio

from hyperdjango.auth.user import (
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard.evaluator import evaluate_guard
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import DenyReason, GuardSpec
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.context import org_context
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.plans import (
    Enforcement,
    Limit,
    Plan,
    PlanRegistry,
    invalidate_plan_cache,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.request import Request
from hyperdjango.security import SecurityEvent, SecurityLog, set_security_log
from hyperdjango.telemetry import metrics as tel_metrics
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    direct_add=True, membership=MembershipMode.MULTI, signup=SignupMode.OPEN
)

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
PLANS.register(
    Plan(
        name="team",
        seats=10,
        entitlements=frozenset({"api", "priority_support"}),
        limits=(Limit("projects", 50, enforcement=Enforcement.REJECT),),
    )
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


def _series(name: str, label: str) -> dict[str, float]:
    """Every labelled value of one metric, keyed by its label value."""
    out: dict[str, float] = {}
    marker = f'{label}="'
    for line in tel_metrics.collect_prometheus_text().decode().splitlines():
        if line.startswith("#") or not line.startswith(name):
            continue
        labels, _, value = line.partition(" ")
        if marker not in labels:
            continue
        key = labels.split(marker, 1)[1].split('"', 1)[0]
        out[key] = out.get(key, 0.0) + float(value)
    return out


def _moved(before: dict[str, float], after: dict[str, float]) -> dict[str, float]:
    return {k: after.get(k, 0.0) - before.get(k, 0.0) for k in set(after) | set(before)}


def _member(user_id: int, org_id: int) -> SessionUser:
    """The real session user the guards read, not a stand-in for one."""
    return SessionUser(
        {
            "id": user_id,
            "username": f"u{user_id}",
            "groups": [],
            "permissions": [],
            "orgs": [
                {
                    "id": org_id,
                    "slug": "acme",
                    "name": "Acme",
                    "default": True,
                    "roles": ["owner"],
                }
            ],
            "active_org_id": org_id,
            "org_roles": ["owner"],
            "org_permissions": [],
        }
    )


def _request(user) -> Request:
    request = Request(method="POST", path="/api/support")
    request.user = user
    request.api_principal = None
    return request


async def _through_guard(requirement, request, org_id: int) -> int:
    """Drive one requirement through the REAL evaluator; returns the status.

    Not the raw ``evaluate_fn``: the counter, the security-log row and the
    denial log line are the evaluator's, and a requirement checked by hand
    would prove nothing about any of them.
    """
    spec = GuardSpec(requirements=(requirement,), route_name="test")
    with org_context(org_id):
        try:
            await evaluate_guard(request, spec)
        except HTTPException as exc:
            return exc.status_code
    return 200


async def test_the_plan_guards_are_registered() -> None:
    """Five requirements, not three."""
    register_org_requirements()
    check("Require.entitlement is attached", callable(Require.entitlement))
    check("Require.seat_available is attached", callable(Require.seat_available))


async def test_entitlement_follows_the_plan(db: Database, service: OrgService) -> None:
    """The verb for Plan.entitlements: allow on the plan that grants it."""
    owner = await make_user(unique("entowner"))
    org = await service.create_org(owner, unique("entorg"), "Entitled Org")
    user = _member(owner.id, org.id)

    status = await _through_guard(
        Require.entitlement("priority_support"), _request(user), org.id
    )
    check(
        "the default plan does not grant priority support",
        status == 403,
        f"status={status}",
    )
    status = await _through_guard(Require.entitlement("api"), _request(user), org.id)
    check("an entitlement the plan grants passes", status == 200, f"status={status}")

    await service.set_plan(owner, org, "team")
    status = await _through_guard(
        Require.entitlement("priority_support"), _request(user), org.id
    )
    check(
        "upgrading the plan opens the guarded route",
        status == 200,
        f"status={status}",
    )


async def test_entitlement_costs_no_query_when_warm(
    db: Database, service: OrgService
) -> None:
    """The design's claim: the common path reads the plan cache, not the database.

    Counted through the platform's own ``execute_wrapper`` hook, so what is
    measured is every statement that actually reached the driver — a cache that
    quietly re-reads would show up here.
    """
    owner = await make_user(unique("warmowner"))
    org = await service.create_org(owner, unique("warmorg"), "Warm Org")
    user = _member(owner.id, org.id)
    requirement = Require.entitlement("api")

    await _through_guard(requirement, _request(user), org.id)  # warms the snapshot

    seen: list[str] = []

    def count(execute, sql, params):
        seen.append(sql)
        return execute(sql, params)

    with db.execute_wrapper(count):
        status = await _through_guard(requirement, _request(user), org.id)

    check("the warm check still allows", status == 200, f"status={status}")
    check(
        "a warm entitlement check runs no query",
        seen == [],
        f"{len(seen)} statement(s): {seen}",
    )

    invalidate_plan_cache(org.id)
    seen.clear()
    with db.execute_wrapper(count):
        await _through_guard(requirement, _request(user), org.id)
    check(
        "a cold one reads the subscription exactly once",
        len(seen) == 1,
        f"{len(seen)} statement(s): {seen}",
    )


async def test_seat_available_reads_the_live_count(
    db: Database, service: OrgService
) -> None:
    """The guard for invite and add-member routes."""
    owner = await make_user(unique("seatowner"))
    org = await service.create_org(owner, unique("seatorg"), "Seat Org")
    user = _member(owner.id, org.id)
    requirement = Require.seat_available()

    status = await _through_guard(requirement, _request(user), org.id)
    check(
        "one of two seats used, so another member fits",
        status == 200,
        f"status={status}",
    )

    second = await make_user(unique("seatmember"))
    await service.add_member(owner, org, second, roles=("member",))
    invalidate_plan_cache(org.id)
    status = await _through_guard(requirement, _request(user), org.id)
    check(
        "the plan's last seat taken, the guard refuses",
        status == 403,
        f"status={status}",
    )

    await service.set_plan(owner, org, "team")
    status = await _through_guard(requirement, _request(user), org.id)
    check("a bigger plan makes room again", status == 200, f"status={status}")


async def test_a_plan_denial_is_counted_and_logged(
    db: Database, service: OrgService
) -> None:
    """A refusal on the guard path is observable; one inside a handler is not."""
    tel_metrics.enable()
    log = SecurityLog(db)
    await log.ensure_table()
    set_security_log(log)
    try:
        owner = await make_user(unique("obsowner"))
        org = await service.create_org(owner, unique("obsorg"), "Observed Org")
        user = _member(owner.id, org.id)

        before = _series("hyperdjango_guard_denials_total", "reason")
        rows_before = len(await log.get_by_event(SecurityEvent.PERMISSION_DENIED))

        status = await _through_guard(
            Require.entitlement("priority_support"), _request(user), org.id
        )
        check("the entitlement refusal is a denial", status == 403, f"status={status}")

        moved = _moved(before, _series("hyperdjango_guard_denials_total", "reason"))
        check(
            "the denial moves hyperdjango_guard_denials_total",
            moved.get(DenyReason.FORBIDDEN.value, 0.0) >= 1.0,
            str(moved),
        )
        rows = await log.get_by_event(SecurityEvent.PERMISSION_DENIED)
        newest = str(rows[0]["detail"]) if rows else ""
        check(
            "the denial writes a security-log row naming the requirement",
            len(rows) > rows_before and "entitlement:priority_support" in newest,
            f"{len(rows)} rows, newest detail={newest!r}",
        )
    finally:
        set_security_log(None)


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

        print("\n── the two plan guards ──")
        await test_the_plan_guards_are_registered()
        await test_entitlement_follows_the_plan(db, service)
        await test_entitlement_costs_no_query_when_warm(db, service)
        await test_seat_available_reads_the_live_count(db, service)
        await test_a_plan_denial_is_counted_and_logged(db, service)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
