"""An organization is deleted with a grace period, an export and a purge — or not at all.

What was wrong. ``organization.delete`` was seeded on the owner role and
checked nowhere (``service.py`` had no deletion verb), and the only way to
delete an organization was the admin's generic delete — later made read-only —
or raw SQL: no grace in which a mistaken or malicious deletion could be taken
back, no copy of the organization's data for its owner, no way for an
application to delete its own tenant rows with it, and RBAC grants scoped to
the dead organization left behind (``hyper_user_groups.tenant_id`` is not a
foreign key).

What the fix is. ``OrgService.schedule_deletion`` (an ACTIVE owner holding
``organization.delete``, or an operator) records a ``pending_deletion`` event
carrying the purge instant: the organization leaves service at once and can be
cancelled (``cancel_deletion``) and exported (``export_organization``) during
the grace, which an owner cannot set below a day. ``purge_due_organizations``
(operator) deletes each due organization in its own transaction: it sends
``org_purging`` with the transaction so the application deletes its own rows in
it (a receiver that raises vetoes that one purge), removes the RBAC rows scoped
to it (``PermissionChecker.purge_tenant``), its and its members' status events
and its row (memberships, invitations, periods and keys cascade), deactivates
its meter accounts, keeps the audit trail with a ``purge_org`` row, and fires
``org_purged`` after COMMIT. Routes outside the claim path serve the owner of an
organization out of service: ``POST /org-deletions/{slug}``,
``POST /org-deletions/{slug}/cancel``, ``GET /org-exports/{slug}`` (NDJSON).

What this proves: scheduling takes the organization out of service with the
purge instant and reason on the event and out of a member's rebuilt session; a
repeat returns the same schedule; an admin without ownership is refused, and an
owner's grace under a day is refused while an operator's zero grace is
accepted; cancelling returns it to service and a second cancel is refused; the
export carries every platform table (no token or password hash, member
accounts reduced to who they are) and the application's exporter, and a
non-owner is refused it; an exporter that is not an async generator is refused
at registration; the purge deletes exactly the due organizations, with the
application's rows, the tenant-scoped grants and the status events, keeps the
audit row, deactivates the meter accounts and announces after COMMIT; a
vetoing receiver rolls back only its own organization; an owner may not run the
purge; and the three routes do the same over HTTP.

Peak RSS from the run JSON: 163 MB.

# hyper-test: db_isolated
"""

import asyncio
import json
from datetime import timedelta

from hyperdjango import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import (
    User,
    UserGroup,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterAccount, MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.export import ExportChunk, register_org_exporter
from hyperdjango.orgs.lifecycle import in_service, out_of_service
from hyperdjango.orgs.models import (
    PENDING_DELETION,
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.principal import SystemActor
from hyperdjango.orgs.roles import PERM_ORG_OPERATE
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgPolicyError,
    OrgService,
    OrgValidationError,
    ensure_org_roles,
)
from hyperdjango.orgs.session import install_session_enrichment
from hyperdjango.orgs.signals import org_purged, org_purging
from hyperdjango.response import Response
from hyperdjango.tenantref import TenantKey
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import StatusEvent

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)

OPS = SystemActor("purger", frozenset({PERM_ORG_OPERATE}))


class DelAppNote(TimestampMixin, Model):
    """The application's own per-organization rows: deleted by its
    org_purging receiver, exported by its exporter."""

    class Meta:
        table = "del_app_notes"

    id: int = Field(primary_key=True, auto=True)
    org_id: int = Field()
    body: str = Field(default="")


class Veto(Exception):
    """An application receiver refusing one organization's purge."""


async def make_user(name: str, **fields) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x", **fields
    )


async def refused(coro, kind: type[Exception] = OrgAuthorizationError) -> bool:
    try:
        await coro
    except kind:
        return True
    return False


async def app_rows(db: Database, org_id: int) -> int:
    return await DelAppNote.objects.using(db).filter(org_id=org_id).count()


async def add_notes(db: Database, org_id: int, *bodies: str) -> None:
    for body in bodies:
        await DelAppNote(org_id=org_id, body=body).save(db=db)


async def export_app_notes(org_id: int, db):
    rows = await DelAppNote.objects.using(db).filter(org_id=org_id).order_by("id").all()
    yield ExportChunk(
        "app_note", tuple({"id": row.id, "body": row.body} for row in rows)
    )


async def session_org_ids(db: Database, user: User) -> set[int]:
    session = await build_session_data(user.id, db, id=user.id, username=user.username)
    return {entry["id"] for entry in session["orgs"]}


async def test_schedule_cancel_export(db: Database, service: OrgService) -> None:
    print("\n── Scheduling and cancelling ──")
    owner = await make_user("d_owner")
    admin = await make_user("d_admin")
    org = await service.create_org(owner, "doomed", "Doomed")
    await service.add_member(owner, org, admin, roles=("admin",))
    await add_notes(db, org.id, "a", "b")

    check(
        "an admin who is not an owner may not schedule the deletion",
        await refused(service.schedule_deletion(admin, org)),
    )
    check(
        "an owner may not name a grace under a day",
        await refused(
            service.schedule_deletion(owner, org, grace=timedelta(hours=1)),
            OrgValidationError,
        ),
    )
    schedule = await service.schedule_deletion(
        owner, org, grace=timedelta(days=2), reason="shutting down"
    )
    event = (
        await StatusEvent.objects.using(db)
        .filter(entity_type="organization", entity_id=org.id, ended_at__isnull=True)
        .first()
    )
    check(
        "scheduling records the purge instant and the reason on the event",
        event is not None
        and event.status == PENDING_DELETION
        and event.reason == "shutting down"
        and event.actor_id == owner.id
        and event.due_at is not None
        and "purge_after" not in event.detail,
        None
        if event is None
        else (event.status, event.reason, event.due_at, event.detail),
    )
    check(
        "it is out of service at once, pending deletion",
        await out_of_service(db, [org.id]) == {org.id: PENDING_DELETION},
    )
    check(
        "and gone from a member's rebuilt session",
        org.id not in await session_org_ids(db, admin),
    )
    again = await service.schedule_deletion(owner, org, grace=timedelta(days=9))
    check(
        "scheduling again returns the schedule that holds",
        again.purge_after == schedule.purge_after,
    )
    check(
        "reactivating a scheduled deletion is refused, naming cancel_deletion",
        await refused(service.set_org_active(owner, org, True), OrgPolicyError),
    )

    print("\n── The export ──")
    check(
        "a non-owner may not export it",
        await refused(service.export_organization(admin, org)),
    )
    chunks = [chunk async for chunk in await service.export_organization(owner, org)]
    models = [chunk.model for chunk in chunks]
    check(
        "the export carries every platform table and the application's",
        {
            "organization",
            "membership",
            "member_account",
            "organization_status_event",
            "activity_event",
            "app_note",
        }
        <= set(models),
        models,
    )
    accounts = [row for c in chunks if c.model == "member_account" for row in c.rows]
    check(
        "a member account is who they are, never their credentials or flags",
        accounts
        and all(
            set(row) <= {"id", "username", "email", "first_name", "last_name"}
            for row in accounts
        ),
        accounts,
    )
    notes = [row for c in chunks if c.model == "app_note" for row in c.rows]
    check("the application's rows are in it", len(notes) == 2, notes)
    check(
        "every row is JSON",
        all(json.dumps(list(chunk.rows)) for chunk in chunks),
    )

    await service.cancel_deletion(owner, org, reason="changed our mind")
    check("cancelling returns it to service", await in_service(db, org.id))
    check(
        "and a second cancel is refused",
        await refused(service.cancel_deletion(owner, org), OrgPolicyError),
    )


async def test_purge(db: Database, service: OrgService) -> None:
    print("\n── The purge ──")
    owner = await make_user("p_owner")
    member = await make_user("p_member")
    due = await service.create_org(owner, "due", "Due")
    await service.add_member(owner, due, member)
    await service.suspend_member(owner, due, member, reason="parting")
    vetoed = await service.create_org(owner, "vetoed", "Vetoed")
    later = await service.create_org(owner, "later", "Later")
    for org in (due, vetoed, later):
        await add_notes(db, org.id, "x")
    await PermissionChecker(db).create_group(
        "org:custom", tenant=TenantKey.org(due.id), org_rank=10
    )
    membership = (
        await Membership.objects.using(db)
        .filter(org_id=due.id, user_id=member.id)
        .first()
    )

    await service.schedule_deletion(OPS, due, grace=timedelta(0), reason="closed")
    await service.schedule_deletion(OPS, vetoed, grace=timedelta(0))
    await service.schedule_deletion(owner, later, grace=timedelta(days=5))
    check(
        "an operator may schedule with no grace",
        [s.org_id for s in await service.due_deletions()] == [due.id, vetoed.id],
        [s.org_id for s in await service.due_deletions()],
    )
    check(
        "an owner may not run the purge",
        await refused(service.purge_due_organizations(owner)),
    )

    heard: list[tuple[int, bool]] = []

    async def delete_app_rows(sender, **kwargs) -> None:
        if kwargs["org_id"] == vetoed.id:
            raise Veto("keep vetoed")
        await (
            DelAppNote.objects.using(kwargs["db"])
            .filter(org_id=kwargs["org_id"])
            .delete()
        )

    async def on_purged(sender, **kwargs) -> None:
        heard.append((kwargs["org_id"], db.in_transaction()))

    org_purging.connect(delete_app_rows, dispatch_uid="del_app_rows")
    org_purged.connect(on_purged, dispatch_uid="del_purged_probe")
    try:
        purged = await service.purge_due_organizations(OPS)
    finally:
        org_purging.disconnect(dispatch_uid="del_app_rows")
        org_purged.disconnect(dispatch_uid="del_purged_probe")

    check(
        "exactly the due, unvetoed organization was purged", purged == [due.id], purged
    )
    check(
        "its row and its memberships are gone",
        await Organization.objects.using(db).filter(id=due.id).first() is None
        and await Membership.objects.using(db).filter(org_id=due.id).count() == 0,
    )
    check("the application's rows went with it", await app_rows(db, due.id) == 0)
    check(
        "the RBAC rows scoped to it are gone",
        await UserGroup.objects.using(db).filter(tenant_id=due.id).count() == 0
        and await db.query_val(
            "SELECT count(*) FROM hyper_groups WHERE tenant_id = $1", due.id
        )
        == 0,
    )
    check(
        "its status events and its members' are gone",
        await StatusEvent.objects.using(db)
        .filter(entity_type="organization", entity_id=due.id)
        .count()
        == 0
        and await StatusEvent.objects.using(db)
        .filter(entity_type="membership", entity_id=membership.id)
        .count()
        == 0,
    )
    audit = (
        await ActivityEvent.objects.using(db)
        .filter(verb="purge_org", tenant_id=due.id)
        .first()
    )
    check(
        "the audit trail keeps a purge row naming the actor",
        audit is not None and audit.actor_username == "system:purger",
    )
    check(
        "its meter accounts are kept, inactive",
        await MeterAccount.objects.using(db).filter(tenant_id=due.id).count() > 0
        and await MeterAccount.objects.using(db)
        .filter(tenant_id=due.id, is_active=True)
        .count()
        == 0,
    )
    check(
        "org_purged was announced once, after COMMIT",
        heard == [(due.id, False)],
        heard,
    )
    check(
        "a vetoed purge rolled back: the organization and its rows remain, scheduled",
        await Organization.objects.using(db).filter(id=vetoed.id).first() is not None
        and await app_rows(db, vetoed.id) == 1
        and await out_of_service(db, [vetoed.id]) == {vetoed.id: PENDING_DELETION},
    )
    check(
        "an organization not yet due is untouched",
        await Organization.objects.using(db).filter(id=later.id).first() is not None
        and await app_rows(db, later.id) == 1,
    )


async def test_http(db: Database) -> None:
    print("\n── Over HTTP ──")
    app = HyperApp(title="org-deletion", debug=False, database=DB_URL)
    auth = SessionAuth(secret="org-deletion-session-secret-0123456789abcdef")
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
        org = await service.create_org(owner, "hdel", "HTTP Deletion")
        client = TestClient(app)
        client.post("/_login", json={"username": "h_owner"})
        response = client.post("/api/org-deletions/hdel", json={"reason": "bye"})
        check(
            "POST /org-deletions/{slug} schedules it",
            response.status == 200
            and response.json().get("state") == "pending_deletion"
            and response.json().get("purge_after")
            and not await in_service(db, org.id),
            f"{response.status} {response.text()[:200]}",
        )
        response = client.get("/api/org-exports/hdel")
        # The test client hands back the handler's Response without draining
        # a streamed body, so the body is read from the stream itself.
        body = b"".join([piece async for piece in response._response._stream_iter])
        lines = [json.loads(line) for line in body.splitlines() if line.strip()]
        check(
            "GET /org-exports/{slug} streams NDJSON during the grace",
            response.status == 200
            and response.headers.get("content-type", "").startswith(
                "application/x-ndjson"
            )
            and lines
            and lines[0]["model"] == "organization"
            and lines[0]["rows"][0]["slug"] == "hdel",
            f"{response.status} {body[:200]!r}",
        )
        response = client.post("/api/org-deletions/hdel/cancel", json={})
        check(
            "POST /org-deletions/{slug}/cancel returns it to service",
            response.status == 200
            and response.json().get("state") == "active"
            and await in_service(db, org.id),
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
        await create_table_for_model(DelAppNote, db=db, drop=True)
        refusal = ""
        try:
            register_org_exporter("broken", lambda org_id, db: [])
        except TypeError as exc:
            refusal = str(exc)
        check(
            "an exporter that is not an async generator is refused at registration",
            "async def" in refusal,
            refusal,
        )
        register_org_exporter("app_notes", export_app_notes, replace=True)
        service = OrgService(db, POLICY)
        await test_schedule_cancel_export(db, service)
        await test_purge(db, service)
        await test_http(db)
    finally:
        await db.execute("DROP TABLE IF EXISTS del_app_notes")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
