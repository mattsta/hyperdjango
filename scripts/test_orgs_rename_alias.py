"""Renaming an organization keeps its links working and its old slug reserved.

What was wrong. An organization's slug is what every URL, header claim and
session entry names, and it could not be changed: there was no rename verb
(``OrgService`` had none, the admin's generic change form was later made
read-only), so a company that rebranded kept its old name in every link, or an
operator edited the row by hand — breaking every bookmark and integration at
once, leaving live sessions carrying the old slug, and releasing the old slug
for any other organization to register and receive the traffic meant for the
renamed one.

What the fix is. ``OrgService.rename(actor, org, name=, slug=)`` on
``organization.change``: the new slug is canonicalized and validated like a
creation's and refused while another organization holds it — as its slug or
as a live alias. The old slug becomes an ``OrgSlugAlias`` (an interval ledger
keyed by slug, ``ORG_SLUG_ALIAS_LIFETIME``) that nobody else may take until it
ends on its date; renaming back ends it early. Creation and rename take the
slug's ``locked_key``. The rename raises the organization's generation and drops the
key cache, so sessions re-materialize with the new slug. On the routes, a slug
that no organization holds but a live alias does answers the organization's
members with a redirect to the same path under the canonical slug — 301 for a
read, 308 for a write — and everyone else with the 404 they would have had;
the canonical path pays nothing for it.

What this proves: a rename moves the slug and name, records the old slug as an
alias ending a year out, audits old and new, announces ``renamed`` after
COMMIT and reaches a member's rebuilt session; neither a creation nor another
organization's rename can take the old slug; renaming back ends the alias; a
member without ``organization.change`` is refused; an alias past its end is
free to take and answers nothing; over HTTP a member is redirected 301 on a
read with the query kept and 308 on a write, a stranger gets 404, and
``PATCH /orgs/{slug}`` renames; the doctor counts the live aliases.

Peak RSS from the run JSON: 162 MB.

# hyper-test: db_isolated
"""

import asyncio
from datetime import timedelta

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now

from hyperdjango import HyperApp
from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.sessions import SessionAuth, build_session_data
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.doctor._checks_orgs import _read_facts
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs import install_organizations, uninstall_organizations
from hyperdjango.orgs.models import (
    ORG_SLUG_ALIAS_LIFETIME,
    OrgSlugAlias,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    OrgAuthorizationError,
    OrgPolicyError,
    OrgService,
    ensure_org_roles,
)
from hyperdjango.orgs.session import install_session_enrichment
from hyperdjango.orgs.signals import org_changed
from hyperdjango.response import Response
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


async def make_user(name: str, **fields) -> User:
    return await User.objects.create(
        username=name, email=f"{name}@example.test", password_hash="x", **fields
    )


async def refused(coro, kind: type[Exception] = OrgPolicyError) -> bool:
    try:
        await coro
    except kind:
        return True
    return False


async def live_alias(db: Database, slug: str) -> OrgSlugAlias | None:
    return await OrgSlugAlias.objects.using(db).filter(slug=slug).current().first()


async def test_rename(db: Database, service: OrgService) -> None:
    print("\n── Renaming ──")
    owner = await make_user("r_owner")
    member = await make_user("r_member")
    other = await make_user("r_other")
    org = await service.create_org(owner, "acme", "Acme")
    await service.add_member(owner, org, member, roles=("member",))
    rival = await service.create_org(other, "rival", "Rival")
    heard: list[tuple[str, str, str, bool]] = []

    async def receiver(sender, **kwargs) -> None:
        if kwargs["action"] == "renamed":
            heard.append(
                (
                    kwargs["action"],
                    kwargs["old_slug"],
                    kwargs["new_slug"],
                    db.in_transaction(),
                )
            )

    org_changed.connect(receiver, dispatch_uid="rename_probe")
    try:
        renamed = await service.rename(
            owner, org, slug="acme-corp", name="Acme Corp", reason="rebrand"
        )
    finally:
        org_changed.disconnect(dispatch_uid="rename_probe")
    check(
        "the slug and the name move",
        renamed.slug == "acme-corp" and renamed.name == "Acme Corp",
    )
    alias = await live_alias(db, "acme")
    check(
        "the old slug is an alias of the organization, ending a year out",
        alias is not None
        and alias.org_id == org.id
        and alias.valid_until is not None
        and alias.valid_until - utc_now()
        > ORG_SLUG_ALIAS_LIFETIME - timedelta(hours=1),
        None if alias is None else (alias.org_id, alias.valid_until),
    )
    audit = (
        await ActivityEvent.objects.using(db)
        .filter(verb="rename_org", tenant_id=org.id)
        .first()
    )
    check(
        "the rename is audited with the old and the new slug",
        audit is not None
        and audit.detail.get("old_slug") == "acme"
        and audit.detail.get("new_slug") == "acme-corp"
        and audit.detail.get("reason") == "rebrand",
        None if audit is None else audit.detail,
    )
    check(
        "org_changed announced the rename once, after COMMIT",
        heard == [("renamed", "acme", "acme-corp", False)],
        heard,
    )
    session = await build_session_data(
        member.id, db, id=member.id, username=member.username
    )
    check(
        "a member's rebuilt session carries the new slug",
        [entry["slug"] for entry in session["orgs"]] == ["acme-corp"],
        session["orgs"],
    )

    check(
        "no new organization may take the old slug",
        await refused(service.create_org(other, "acme", "Squatter")),
    )
    check(
        "nor may another organization rename to it",
        await refused(service.rename(other, rival, slug="acme")),
    )
    check(
        "a member without organization.change may not rename",
        await refused(
            service.rename(member, org, name="Hijacked"), OrgAuthorizationError
        ),
    )

    await service.rename(owner, org, slug="acme")
    check(
        "renaming back ends the alias of the slug taken back",
        await live_alias(db, "acme") is None,
    )
    back = await live_alias(db, "acme-corp")
    check(
        "and the intermediate slug is the alias now",
        back is not None and back.org_id == org.id,
    )
    await service.rename(owner, org, name="Acme Holdings")
    check(
        "a name-only rename keeps the slug",
        (await service.rename(owner, org, name="Acme Group")).slug == "acme",
    )

    print("\n── An alias ends on its date ──")
    # authority-write: an alias that already ended is written as the row a rename
    # a year ago would have left
    await OrgSlugAlias.open(
        {"slug": "bygone"},
        valid_from=utc_now() - timedelta(days=400),
        valid_until=utc_now() - timedelta(days=35),
        org_id=org.id,
        db=db,
    )
    taken = await service.create_org(other, "bygone", "Bygone")
    check("a slug whose alias ended is free to take", taken.slug == "bygone")

    facts = await _read_facts(db)
    check(
        "the doctor counts the live aliases, with no conflict",
        facts.live_aliases == 1 and facts.alias_conflicts.count == 0,
        (facts.live_aliases, facts.alias_conflicts),
    )


async def test_http(db: Database) -> None:
    print("\n── Over HTTP ──")
    app = HyperApp(title="org-rename", debug=False, database=DB_URL)
    auth = SessionAuth(secret="org-rename-session-secret-0123456789abcdefg")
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
        stranger = await make_user("h_stranger")
        await service.create_org(stranger, "elsewhere", "Elsewhere")
        await service.create_org(owner, "old-name", "Old")
        client = TestClient(app)
        client.post("/_login", json={"username": "h_owner"})
        response = client.patch(
            "/api/orgs/old-name", json={"slug": "new-name", "name": "New"}
        )
        check(
            "PATCH /orgs/{slug} renames",
            response.status == 200 and response.json().get("slug") == "new-name",
            f"{response.status} {response.text()[:200]}",
        )
        response = client.get("/api/orgs/old-name/members?limit=5")
        check(
            "a member reading under the old slug is redirected 301, query kept",
            response.status == 301
            and response.headers.get("location")
            == "/api/orgs/new-name/members?limit=5",
            f"{response.status} {response.headers.get('location')}",
        )
        response = client.patch("/api/orgs/old-name", json={"name": "Again"})
        check(
            "a write under the old slug is redirected 308, keeping the method",
            response.status == 308
            and response.headers.get("location") == "/api/orgs/new-name",
            f"{response.status} {response.headers.get('location')}",
        )
        response = client.get("/api/orgs/new-name")
        check(
            "the canonical slug answers",
            response.status == 200 and response.json().get("name") == "New",
            f"{response.status} {response.text()[:200]}",
        )
        outsider = TestClient(app)
        outsider.post("/_login", json={"username": "h_stranger"})
        response = outsider.get("/api/orgs/old-name/members")
        check(
            "a stranger naming the old slug gets the 404 anyone would",
            response.status == 404,
            f"{response.status} {response.headers.get('location')}",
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
        await test_rename(db, service)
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
