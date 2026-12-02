# hyper-test: db_isolated
"""Every principal answers ``via``: how the caller standing as ``request.user``
was established.

What was wrong: only ``OrgPrincipal`` carried ``via`` (a bare string), so a
service that needed to tell a person from a machine read
``request.api_principal`` instead and re-derived the answer:
``"api_key" if request.api_principal is not None else "session"``. Each copy
also re-derived the member a key acts as and its roles, from a second object
beside ``request.user`` that the platform already made the request's identity.
An organization-owned key (a service account: no member behind it) read as
``"api_key"``, indistinguishable from a person's key, while one service refused
it as "not bound to a member" and another attributed nothing to it.

``via`` is now a ``PrincipalVia`` on every principal type — ``SESSION`` for
``User`` and ``SessionUser``, ``ANONYMOUS`` for ``AnonymousUser``, ``API_KEY``
for a user-owned key and for a member's organization key, ``SERVICE`` for an
organization-owned key — answered by a pinned class attribute where it is
constant, so no request allocates or stores anything for it.

What the test proves:

- ``User``, ``SessionUser`` and ``AnonymousUser`` answer ``SESSION``,
  ``SESSION`` and ``ANONYMOUS`` from the class, with no per-instance slot;
- a ``UserKeyPrincipal`` answers ``API_KEY``;
- through the real ``OrgAPIKeyAuth`` middleware, a member's organization key
  makes ``request.user.via`` ``API_KEY`` with the member's id, and an
  organization-owned key makes it ``SERVICE`` with no id and a ``service:``
  label — the same answers ``request.api_principal`` carries;
- the value compares equal to the string it replaced and serializes as it.
"""

import asyncio

from hyperdjango.auth.user import (
    AnonymousUser,
    PrincipalVia,
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.auth.user_api_keys import UserKeyPrincipal
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.native import fast_json_dumps
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.request import Request
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TABLE = "principal_via_keys"


class ViaKey(OrgAPIKeyMixin, TimestampMixin):
    """The organization key model under test."""

    class Meta:
        table = TABLE

    class TokenConfig:
        keys = [SigningKey(secret="principal-via-test-secret-0123456789", version=1)]
        key_display_prefix = "sk_via_"

    id: int = Field(primary_key=True, auto=True)


async def _echo(request):
    return request


def constant_answers() -> None:
    print("\n── The types that answer from the class ──")
    session = SessionUser({"id": 7, "username": "ada"})
    check("a session is a person signed in", session.via is PrincipalVia.SESSION)
    check(
        "an account loaded for a request is a person signed in",
        User(username="ada").via is PrincipalVia.SESSION,
    )
    check(
        "nobody signed in is anonymous", AnonymousUser().via is PrincipalVia.ANONYMOUS
    )
    key = UserKeyPrincipal(
        user_id=7,
        user_name="ada",
        user_email="",
        groups=frozenset(),
        permissions=frozenset(),
        scopes=frozenset({"*"}),
        key_id=3,
    )
    check("a user-owned key acts by key", key.via is PrincipalVia.API_KEY)
    check(
        "the constant is the class's, not a slot each principal stores",
        "via" not in SessionUser.__slots__ and "via" not in UserKeyPrincipal.__slots__,
        f"{SessionUser.__slots__} {UserKeyPrincipal.__slots__}",
    )
    check(
        "it compares equal to the string it replaced",
        PrincipalVia.API_KEY == "api_key" and PrincipalVia.SERVICE == "service",
    )
    check(
        "and serializes as that string",
        fast_json_dumps({"via": PrincipalVia.API_KEY}) == b'{"via":"api_key"}',
        repr(fast_json_dumps({"via": PrincipalVia.API_KEY})),
    )


async def through_the_middleware() -> None:
    print("\n── Organization keys through OrgAPIKeyAuth ──")
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(ViaKey, db=db)

        member = await User.objects.create(
            username="via-member", email="via-member@example.test", password_hash="x"
        )
        # authority-write: a fixture organization; this file tests what a key principal answers, not how an organization is created
        org = await Organization.objects.create(slug="via-org", name="Via Org")
        # authority-write: the key creator's active membership, which a member's key needs to act
        await Membership.objects.create(user_id=member.id, org_id=org.id)
        members_key = await ViaKey.generate(
            org_id=org.id, created_by_user_id=member.id, name="ci"
        )
        org_key = await ViaKey.generate(
            org_id=org.id, created_by_user_id=None, name="integration"
        )
        auth = OrgAPIKeyAuth(model=ViaKey, db=db)

        person = Request(
            method="GET",
            path="/",
            headers={"authorization": f"Bearer {members_key.raw_key}"},
        )
        await auth(person, _echo)
        check(
            "a member's key makes the request's user act by key, as the member",
            person.user.via is PrincipalVia.API_KEY and person.user.id == member.id,
            f"{person.user.via!r} {person.user.id}",
        )
        check(
            "and the principal the platform reads agrees",
            person.api_principal.via is PrincipalVia.API_KEY,
        )

        service = Request(
            method="GET", path="/", headers={"x-api-key": org_key.raw_key}
        )
        await auth(service, _echo)
        check(
            "an organization-owned key makes the request's user a service",
            service.user.via is PrincipalVia.SERVICE and service.user.id is None,
            f"{service.user.via!r} {service.user.id}",
        )
        check(
            "labelled as a service, never as a person's key",
            service.user.username == f"service:org{org.id}",
            service.user.username,
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    constant_answers()
    asyncio.run(through_the_middleware())
    return finish()


if __name__ == "__main__":
    run_main(main)
