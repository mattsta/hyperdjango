"""An organization's and a member's lifecycle is a timeline with who and why, not a flag.

What was wrong. ``Organization.is_active`` was a bare boolean and
``Membership.state`` a bare enum: ``set_org_active(actor, org, active)`` and
``suspend_member``/``unsuspend_member`` took no reason and kept no history
(``service.py`` wrote the column and one audit row saying ``{"active": ...}``),
so "who took Globex offline, when, why, and how often" had no answer. There
was one switch for two parties: the operator's suspension for non-payment and
the owner's own deactivation wrote the same column, so an owner reactivating
lifted the vendor's suspension. The shipped multi-tenant service therefore
wrote ``org.is_active`` itself beside its own timeline (skipping the audit
row, the signal and the key-cache drop), and there were no routes to suspend a
member or deactivate an organization with a reason.

What the fix is. ``Organization`` and ``Membership`` carry
``StatusTimelineMixin``. An organization is out of service while an event of
its ``lifecycle`` category (the owner's ``deactivated`` / ``pending_deletion``)
or its ``suspension`` category (the operator's ``suspended``) holds; the
``is_active`` column is gone and every reader — session materialization, the
key verifier on a cache miss, the write lock, the switch route, the doctor —
asks the timeline, none of them per request. ``set_org_active(..., reason=)``
is the owner's switch and only ends a deactivation; ``suspend_org`` /
``unsuspend_org`` are the operator's (``organization.operate``, a system actor
included). A member suspension is an event on the membership's timeline and
``state`` its projection, written in the same transaction. Every write is in
the service's transaction and announced after COMMIT; each raises the policy
generation once. ``POST /orgs/{slug}/deactivate`` and
``POST /orgs/{slug}/members/{id}/suspend|unsuspend`` take a reason; the audit
route's first page carries the organization's service history.

What this proves: the table has no ``is_active`` column; a deactivation
records an event with the owner and the reason, takes the organization out of
every rebuilt session and out of writes, and a repeat changes nothing; the
owner's reactivation ends it recording who and why; an owner may not suspend,
an operator's suspension survives the owner's reactivation and only the
operator lifts it, and a system actor may; a rolled-back deactivation leaves
no event and the organization in service; a member suspension records its
reason and actor with the state projected, reactivation ends it, and removing
a suspended member ends its event; over HTTP, a member is suspended with a
reason, the owner deactivates with a reason, and the audit page lists the
service history newest first.

Peak RSS from the run JSON: 154 MB.

# hyper-test: db_isolated
"""

import asyncio
from datetime import timedelta

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.lifecycle import in_service, lifecycle_statuses, out_of_service
from hyperdjango.orgs.models import (
    DEACTIVATED,
    LIFECYCLE,
    SUSPENDED,
    SUSPENSION,
    Membership,
    MembershipState,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.principal import SystemActor
from hyperdjango.orgs.roles import PERM_ORG_OPERATE
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgInactiveError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.orgs.session import install_session_enrichment
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.timeline import StatusEvent

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


class FailsAfterEvent(OrgService):
    """A lifecycle write whose transaction fails after the event row."""

    async def _announce_lifecycle(self, *args, **kwargs) -> None:
        raise RuntimeError("fail inside the transaction")


async def make_user(name: str, **fields) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x", **fields
    )


async def events(db: Database, entity: str, entity_id: int) -> list[StatusEvent]:
    return (
        await StatusEvent.objects.using(db)
        .filter(entity_type=entity, entity_id=entity_id)
        .order_by("id")
        .all()
    )


async def session_org_ids(db: Database, user: User) -> set[int]:
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    return {entry["id"] for entry in session["orgs"]}


async def refused(coro, kind: type[Exception] = OrgAuthorizationError) -> bool:
    try:
        await coro
    except kind:
        return True
    return False


async def test_organization(db: Database, service: OrgService) -> None:
    print("\n── The owner's switch ──")
    columns = await db.query(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'hyper_organizations'"
    )
    check(
        "the organizations table has no is_active column",
        "is_active" not in {row["column_name"] for row in columns},
        str([row["column_name"] for row in columns]),
    )
    owner = await make_user("lc_owner")
    member = await make_user("lc_member")
    root = await make_user("lc_root", is_superuser=True)
    org = await service.create_org(owner, "lcorg", "Lifecycle Org")
    await service.add_member(owner, org, member)

    await service.set_org_active(owner, org, False, reason="closing the account")
    rows = await events(db, "organization", org.id)
    check(
        "a deactivation is an event with the owner and the reason",
        len(rows) == 1
        and rows[0].category == LIFECYCLE
        and rows[0].status == DEACTIVATED
        and rows[0].actor_id == owner.id
        and rows[0].reason == "closing the account"
        and rows[0].ended_at is None,
        [(r.category, r.status, r.actor_id, r.reason) for r in rows],
    )
    check(
        "the organization is out of service, and says why",
        await out_of_service(db, [org.id]) == {org.id: DEACTIVATED},
    )
    check(
        "a rebuilt session no longer holds it",
        org.id not in await session_org_ids(db, member),
    )
    check(
        "and it takes no writes that grant access",
        await refused(
            service.add_member(owner, org, await make_user("lc_late")),
            OrgInactiveError,
        ),
    )
    await service.set_org_active(owner, org, False, reason="again")
    check(
        "deactivating it again changes nothing",
        len(await events(db, "organization", org.id)) == 1,
    )

    await service.set_org_active(owner, org, True, reason="reopened")
    rows = await events(db, "organization", org.id)
    check(
        "reactivating ends the event, recording who and why",
        len(rows) == 1
        and rows[0].ended_at is not None
        and rows[0].ended_by == owner.id
        and rows[0].end_reason == "reopened",
        [(r.ended_at, r.ended_by, r.end_reason) for r in rows],
    )
    check(
        "and it is in service again, in rebuilt sessions",
        await in_service(db, org.id) and org.id in await session_org_ids(db, member),
    )

    print("\n── The operator's switch is a separate one ──")
    check(
        "an owner may not suspend",
        await refused(service.suspend_org(owner, org, reason="self")),
    )
    await service.suspend_org(root, org, reason="unpaid invoice")
    check(
        "the operator's suspension takes it out of service",
        await lifecycle_statuses(db, org.id) == {SUSPENSION: SUSPENDED},
    )
    await service.set_org_active(owner, org, False, reason="owner too")
    await service.set_org_active(owner, org, True, reason="owner back")
    check(
        "the owner reactivating does not lift the operator's suspension",
        await out_of_service(db, [org.id]) == {org.id: SUSPENDED},
    )
    billing = SystemActor("billing", frozenset({PERM_ORG_OPERATE}))
    await service.unsuspend_org(billing, org, reason="paid")
    check("a system actor lifts it", await in_service(db, org.id))
    history = await service.lifecycle_history(owner, org)
    check(
        "the history lists every event, newest first, each with its reason",
        [(r.category, r.status, r.reason) for r in history]
        == [
            (LIFECYCLE, DEACTIVATED, "owner too"),
            (SUSPENSION, SUSPENDED, "unpaid invoice"),
            (LIFECYCLE, DEACTIVATED, "closing the account"),
        ],
        [(r.category, r.status, r.reason) for r in history],
    )

    print("\n── A rolled-back change leaves nothing ──")
    failed = await refused(
        FailsAfterEvent(db, POLICY).set_org_active(owner, org, False, reason="x"),
        RuntimeError,
    )
    check(
        "the write failed inside its transaction",
        failed,
    )
    check(
        "and left no event and the organization in service",
        len(await events(db, "organization", org.id)) == 3
        and await in_service(db, org.id),
    )


async def test_expiry_on_the_platform_clock(db: Database, service: OrgService) -> None:
    """An event's ``expires_at`` is written on the platform clock (the
    timeline's ``expires_in``), so every read judges it on that clock: the
    ORM read ``out_of_service`` and the SQL one ``in_service_sql`` that the
    session's membership read folds in. The database's ``now()`` has not
    moved; were the session's read judged on it, the suspension that ended for
    the timeline would still hold the organization out of the session."""
    print("\n── An expiry is judged on the clock it was written on ──")
    owner = await make_user("pc_owner")
    member = await make_user("pc_member")
    org = await service.create_org(owner, "pcorg", "Platform Clock Org")
    await service.add_member(owner, org, member)
    # authority-write: a suspension that EXPIRES, which suspend_org (no expiry) cannot write; this checks how an expiry is judged, not how a suspension is made
    await org.set_status(
        SUSPENSION, SUSPENDED, reason="an hour", expires_in=timedelta(hours=1), db=db
    )
    check(
        "while it holds, the organization is out of service and out of a "
        "rebuilt session",
        await out_of_service(db, [org.id]) == {org.id: SUSPENDED}
        and org.id not in await session_org_ids(db, member),
    )
    with shifted_wall_clock() as clock:
        clock.advance(timedelta(hours=2))
        check(
            "two hours on the platform clock it has expired for the timeline and "
            "for the session's membership read alike",
            await in_service(db, org.id)
            and org.id in await session_org_ids(db, member),
        )


async def test_membership(db: Database, service: OrgService) -> None:
    print("\n── A member's suspension ──")
    owner = await make_user("m_owner")
    member = await make_user("m_member")
    org = await service.create_org(owner, "morg", "Member Org")
    await service.add_member(owner, org, member)
    membership = await service.suspend_member(
        owner, org, member, reason="left the building"
    )
    rows = await events(db, "membership", membership.id)
    check(
        "a suspension is an event with the actor and the reason",
        len(rows) == 1
        and rows[0].status == SUSPENDED
        and rows[0].actor_id == owner.id
        and rows[0].reason == "left the building"
        and rows[0].tenant_id == org.id,
        [(r.status, r.actor_id, r.reason, r.tenant_id) for r in rows],
    )
    check(
        "and the state column is its projection",
        membership.state is MembershipState.SUSPENDED,
    )
    await service.unsuspend_member(owner, org, member, reason="back")
    rows = await events(db, "membership", membership.id)
    check(
        "reactivation ends the event with who and why",
        len(rows) == 1
        and rows[0].ended_by == owner.id
        and rows[0].end_reason == "back",
    )
    await service.suspend_member(owner, org, member, reason="again")
    await service.remove_member(owner, org, member)
    rows = await events(db, "membership", membership.id)
    check(
        "removing a suspended member ends its open event",
        len(rows) == 2 and all(r.ended_at is not None for r in rows),
        [(r.status, r.ended_at) for r in rows],
    )


async def test_http(db: Database) -> None:
    print("\n── Over HTTP ──")
    app = HyperApp(title="org-lifecycle", debug=False, database=DB_URL)
    auth = SessionAuth(secret="org-lifecycle-session-secret-0123456789abcd")
    app.use(auth)
    service = install_organizations(app, policy=POLICY, routes_prefix="/api")

    @app.post("/_login")
    async def login(request):
        body = await request.json()
        user = await User.objects.filter(username=body["username"]).first()
        session = await build_session_data(
            user.id, db, id=user.id, username=user.username
        )
        response = Response.json({"ok": True})
        auth.login(response, session, request)
        return response

    try:
        owner = await make_user("h_owner")
        member = await make_user("h_member")
        org = await service.create_org(owner, "horg", "HTTP Org")
        await service.add_member(owner, org, member)
        client = TestClient(app)
        client.post("/_login", json={"username": "h_owner"})

        response = client.post(
            f"/api/orgs/horg/members/{member.id}/suspend", json={"reason": "audit"}
        )
        stored = (
            await Membership.objects.using(db)
            .filter(org_id=org.id, user_id=member.id)
            .first()
        )
        check(
            "POST …/members/{id}/suspend suspends with the reason",
            response.status == 200
            and response.json().get("state") == "suspended"
            and (await events(db, "membership", stored.id))[0].reason == "audit",
            f"{response.status} {response.text()[:200]}",
        )
        response = client.post(
            f"/api/orgs/horg/members/{member.id}/unsuspend", json={"reason": "ok"}
        )
        check(
            "POST …/members/{id}/unsuspend returns them to active",
            response.status == 200 and response.json().get("state") == "active",
            f"{response.status} {response.text()[:200]}",
        )
        await service.suspend_org(
            SystemActor("ops", frozenset({PERM_ORG_OPERATE})), org, reason="probe"
        )
        await service.unsuspend_org(
            SystemActor("ops", frozenset({PERM_ORG_OPERATE})), org, reason="done"
        )
        client.post("/_login", json={"username": "h_owner"})
        response = client.get("/api/orgs/horg/audit")
        lifecycle = (
            response.json().get("lifecycle", []) if response.status == 200 else []
        )
        check(
            "the audit page carries the service history with its reasons",
            response.status == 200
            and [(e["status"], e["reason"], e["end_reason"]) for e in lifecycle]
            == [("suspended", "probe", "done")],
            f"{response.status} {response.text()[:300]}",
        )
        response = client.post("/api/orgs/horg/deactivate", json={"reason": "x" * 501})
        check(
            "a reason past its bound is refused by name, and nothing changes",
            response.status == 400
            and "reason" in response.json().get("errors", {})
            and await in_service(db, org.id),
            f"{response.status} {response.text()[:200]}",
        )
        response = client.post(
            "/api/orgs/horg/deactivate", json={"reason": "wind down"}
        )
        check(
            "POST /orgs/{slug}/deactivate takes it out of service with the reason",
            response.status == 200
            and response.json().get("state") == "deactivated"
            and await out_of_service(db, [org.id]) == {org.id: DEACTIVATED},
            f"{response.status} {response.text()[:200]}",
        )
    finally:
        uninstall_organizations(app)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    install_session_enrichment(POLICY)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)
        service = OrgService(db, POLICY)
        await test_organization(db, service)
        await test_expiry_on_the_platform_clock(db, service)
        await test_membership(db, service)
        await test_http(db)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
