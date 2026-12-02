#!/usr/bin/env python3
"""A key principal's one membership is a MembershipEntry, like everyone else's.

Every principal the platform defines answers ``orgs`` with a tuple of
:class:`~hyperdjango.auth.user.MembershipEntry` — the decided shape whose whole
point is that no reader has to know how the session store round-tripped it.
``OrgPrincipal`` answered with a tuple of raw dicts holding ``id`` and
``roles``: the session's WIRE form, handed out as the interface, while its own
docstring claimed the shape every other principal returns.

Nothing failed loudly because the two in-package readers of ``orgs`` reach it
through ``org_entry``, and the guard returns early for a principal before
it gets there. The reader that did NOT return early is the admin's organization
switcher: given a request whose identity is a key principal — which is exactly
what ``OrgAPIKeyAuth`` assigns — ``_switcher_entries`` calls ``to_session()`` on
each entry and raised an attribute error on a dict, so the panel 500'd instead
of offering the caller their own organization.

A key principal has exactly one membership, its organization, and the values
that entry needs are already on the principal. It now builds a real one.

The labels were the other half. A session-projected principal fills the slug
and name from the session's own materialized entry, but the middleware that
resolves an API key left them empty — and it is the one place they can be had.
It already loads the organization row, to decide whether the organization is
active at all; nothing downstream of it has that row, so a principal that left
without the labels could never acquire them. The entry a key-authenticated
caller answered ``orgs`` with therefore had a blank slug and a blank name, and
the admin's organization switcher offered that caller a nameless row where its
own organization should be. They are read off the row that is already loaded
now.

The checks: ``org_entry`` and ``roles_in`` answer for a principal by
attribute; the guard's ``org_member`` and ``org_role`` decide correctly when
the principal is the request's identity rather than its api_principal, which is
the path that reaches ``org_entry``; the admin switcher returns the
principal's own organization instead of raising; the session projection carries
the slug and name across; and a real key, verified by the real middleware
against a real organization row, produces a principal whose one membership
names the organization it belongs to. Restoring the dict fails the shape
checks; dropping the labels fails the key ones.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.user import (
    MembershipEntry,
    SessionUser,
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.guard.requirements import Require
from hyperdjango.guard.types import GuardContext
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.admin import _switcher_entries
from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
from hyperdjango.orgs.context import current_principal, org_context
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.principal import OrgPrincipal, roles_in
from hyperdjango.request import Request
from hyperdjango.signing import SigningKey
from hyperdjango.tenancy import tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
KEY_TABLE = "org_principal_membership_keys"

ACME = {"id": 7, "slug": "acme", "name": "Acme", "default": True, "roles": ["admin"]}

KEY_PRINCIPAL = OrgPrincipal(
    org_id=7,
    user_id=3,
    scopes=frozenset({"read"}),
    via="api_key",
    org_roles=frozenset({"admin", "support"}),
)


class LabelKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete organization key model, so a real key can be verified."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="org-principal-membership-secret-0123456", version=1)]
        key_display_prefix = "sk_lbl_"

    id: int = Field(primary_key=True, auto=True)


async def _echo(request):
    """Terminal middleware link: hands back the request it was given."""
    return request


def make_request(user=None, principal=None) -> Request:
    request = Request(method="GET", path="/")
    request.user = user
    request.api_principal = principal
    return request


async def decide(requirement, request, org_id: int) -> bool:
    ctx = GuardContext()
    with org_context(org_id):
        return await requirement.evaluate_fn(request, ctx) is None


async def run_tests() -> None:
    register_org_requirements()

    entries = KEY_PRINCIPAL.orgs
    check("a principal answers with exactly one membership", len(entries) == 1)
    entry = entries[0]
    check(
        "and it is a MembershipEntry, not the session's wire dict",
        isinstance(entry, MembershipEntry),
        type(entry).__name__,
    )
    check("carrying the organization it acts inside", entry.id == 7, str(entry.id))
    check(
        "and the roles it holds there, as a frozenset",
        entry.roles == frozenset({"admin", "support"}),
        str(entry.roles),
    )
    check(
        "the one membership is the one it defaults into",
        entry.default is True,
    )
    check(
        "and it survives the session wire form its readers write",
        entry.to_session()["id"] == 7
        and entry.to_session()["roles"] == ["admin", "support"],
        str(entry.to_session()),
    )

    found = KEY_PRINCIPAL.org_entry(7)
    check(
        "org_entry finds the principal's own organization",
        found is not None and found.id == 7,
        repr(found),
    )
    check("and finds nothing in another one", KEY_PRINCIPAL.org_entry(9) is None)
    check(
        "roles_in answers from the entry for a non-active organization",
        roles_in(
            OrgPrincipal(org_id=9, user_id=3, scopes=frozenset(), via="api_key"), 9
        )
        == frozenset(),
    )
    check(
        "and answers the principal's roles for its own",
        roles_in(KEY_PRINCIPAL, 7) == frozenset({"admin", "support"}),
    )

    # The guard path that reaches org_entry: the principal is the request's
    # IDENTITY (which is how OrgAPIKeyAuth leaves it) with no api_principal set,
    # so org_member and org_role read the membership tuple rather than the
    # principal's own early-return branch.
    identity = make_request(user=KEY_PRINCIPAL, principal=None)
    check(
        "org_member admits a principal-as-identity in its organization",
        await decide(Require.org_member(), identity, 7),
    )
    check(
        "and refuses it in another",
        not await decide(Require.org_member(), identity, 9),
    )
    check(
        "org_role admits a role the principal holds there",
        await decide(Require.org_role("admin"), identity, 7),
    )
    check(
        "and refuses one it does not",
        not await decide(Require.org_role("billing"), identity, 7),
    )

    switcher = await _switcher_entries(None, identity)
    check(
        "the admin switcher offers the principal its own organization",
        switcher == [entry.to_session()],
        str(switcher),
    )

    # The session projection has the slug and name on the membership the
    # session materialized, so the principal it builds carries them.
    session_user = SessionUser(
        {
            "id": 1,
            "username": "m",
            "groups": [],
            "permissions": [],
            "orgs": [ACME],
            "active_org_id": 7,
            "org_roles": ["admin"],
            "org_permissions": [],
        }
    )
    with tenant_context(7, kind="org"):
        projected = current_principal(make_request(user=session_user))
    check(
        "a session-projected principal names its organization",
        projected is not None
        and projected.org_slug == "acme"
        and projected.org_name == "Acme",
        repr(projected),
    )
    check(
        "and its one entry carries that slug through",
        projected.orgs[0].slug == "acme" and projected.orgs[0].id == 7,
        str(projected.orgs),
    )

    await check_key_principal_labels()


async def check_key_principal_labels() -> None:
    """A verified key names its organization, through the real middleware.

    The whole path, against real rows: an organization, a member, a key minted
    for it, and ``OrgAPIKeyAuth`` turning the raw key back into the principal a
    request acts as. What the checks read is the membership that principal
    answers ``orgs`` with — the thing every reader of an organization displays —
    and it has to name the organization, not merely point at its id.
    """
    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(LabelKey, db=db)

        member = await User.objects.create(
            username="label-member",
            email="label-member@example.test",
            password_hash="x",
        )
        # authority-write: a fixture organization; this file tests the principal's labels, not how one is created
        org = await Organization.objects.create(slug="labels-org", name="Labels Org")
        # A key acts as its creator, and only while the creator is an ACTIVE
        # member: without a membership row the key is refused.
        # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
        await Membership.objects.create(user_id=member.id, org_id=org.id)
        minted = await LabelKey.generate(
            org_id=org.id,
            created_by_user_id=member.id,
            name="labels",
            scopes="read",
        )

        middleware = OrgAPIKeyAuth(model=LabelKey, db=db)
        request = Request(method="GET", path="/", headers={"x-api-key": minted.raw_key})
        await middleware(request, _echo)
        principal = request.api_principal
        check(
            "a verified key establishes a principal",
            isinstance(principal, OrgPrincipal),
            type(principal).__name__,
        )
        check(
            "which carries the organization's slug, off the row the key "
            "resolution already loaded",
            principal.org_slug == "labels-org",
            repr(principal.org_slug),
        )
        check(
            "and its name",
            principal.org_name == "Labels Org",
            repr(principal.org_name),
        )
        key_entry = principal.orgs[0]
        check(
            "so the membership it answers with names the organization",
            key_entry.slug == "labels-org" and key_entry.name == "Labels Org",
            f"slug={key_entry.slug!r} name={key_entry.name!r}",
        )
        check(
            "and still addresses it by id",
            key_entry.id == org.id,
            str(key_entry.id),
        )
        check(
            "the labels survive the session wire form a reader writes",
            key_entry.to_session()["slug"] == "labels-org"
            and key_entry.to_session()["name"] == "Labels Org",
            str(key_entry.to_session()),
        )
        switcher = await _switcher_entries(
            None, make_request(user=principal, principal=None)
        )
        check(
            "so the admin switcher offers a named organization, not a blank row",
            switcher == [key_entry.to_session()],
            str(switcher),
        )
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
