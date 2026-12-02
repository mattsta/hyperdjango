"""Organization input is refused by its field's declaration, by name, never as a 500.

What was wrong. ``normalize_slug`` deleted what it could not use, so ``аcme``
(Cyrillic а) silently became ``cme``. Organization names were unbounded and a
NUL reached PostgreSQL as a server error; settings values of NaN or holding a
NUL did the same. A naive ``expires_at`` was silently read as UTC. Metering
account ids accepted ``٣`` and ``007`` as organization 3 and 7. A 5000-digit
organization claim reached ``int()`` in the membership lookup and raised
instead of missing. Two creators naming one slug concurrently: the loser got a
raw ``IntegrityError``. The service's ``list_invites`` loaded every invitation
ever issued and filtered in Python; there was no service verb to purge finished
invitations or long-revoked keys, no operator transfer away from a named owner,
and ``set_default`` wrote no audit row.

What the fix is. The constraints live on the model fields (``Organization.slug``
is a DNS label, ``.name`` refuses controls and bidi overrides, ``.settings``
holds only JSON of bounded size, ``OrgInvite.email`` is one address); the
service validates through those same validators (``OrgValidationError``, 400,
naming the field) and the request serializers take their bounds from them.
Claims and account ids are parsed to one spelling within the id range. A lost
unique race maps to the pre-check's refusal. Listings page in SQL; the
operator verbs exist on the service and are audited.

What this proves, each at the service boundary: the refusal is the named one
and nothing was written.

# hyper-test: db_isolated
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.user import (
    User,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.metering import org_account, parse_account
from hyperdjango.orgs.models import (
    Organization,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import (
    OrgService,
    OrgValidationError,
    _validated_expiry,
    ensure_org_roles,
    normalize_slug,
)
from hyperdjango.orgs.session import lookup_membership
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


def refused_with(fn, kind: type[Exception]) -> bool:
    try:
        fn()
    except kind:
        return True
    return False


async def arefused(coro, kind: type[Exception], field: str = "") -> bool:
    try:
        await coro
    except kind as exc:
        return not field or (isinstance(exc, OrgValidationError) and exc.field == field)
    return False


def pure_checks() -> None:
    print("\n── Slugs are refused, never rewritten ──")
    check(
        "Cyrillic а is refused",
        refused_with(lambda: normalize_slug("аcme"), OrgValidationError),
    )
    check(
        "a zero-width space is refused",
        refused_with(
            lambda: normalize_slug("ac" + chr(0x200B) + "me"), OrgValidationError
        ),
    )
    check("ASCII punctuation still folds", normalize_slug("Acme  Inc!") == "acme-inc")
    check(
        "longer than a DNS label is refused",
        refused_with(lambda: normalize_slug("a" * 64), OrgValidationError),
    )

    print("\n── Account ids have one spelling ──")
    check("org:3 parses", parse_account(org_account(3)).org_id == 3)
    check(
        "an Arabic-Indic digit is refused",
        refused_with(
            lambda: parse_account(org_account(3).replace("3", "٣")), ValueError
        ),
    )
    check(
        "a zero-padded id is refused",
        refused_with(
            lambda: parse_account(org_account(7).replace("7", "007")), ValueError
        ),
    )

    print("\n── A naive expiry is refused ──")
    check(
        "naive is refused",
        refused_with(
            lambda: _validated_expiry("2031-01-01T00:00:00"), OrgValidationError
        ),
    )
    check(
        "an offset is accepted",
        _validated_expiry("2031-01-01T00:00:00+00:00") is not None,
    )


async def run_tests() -> None:
    pure_checks()
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await MeterEngine(db).ensure_tables()
        await ensure_org_roles(db)
        service = OrgService(db, POLICY)
        owner = await User.objects.create(
            username="own", email="own@example.test", password_hash="x"
        )

        print("\n── Names ──")
        check(
            "a NUL in a name is refused by field",
            await arefused(
                service.create_org(owner, "nul", "a\x00b"), OrgValidationError, "name"
            ),
        )
        check(
            "a bidi override is refused",
            await arefused(
                service.create_org(owner, "bidi", "a" + chr(0x202E) + "b"),
                OrgValidationError,
                "name",
            ),
        )
        check(
            "201 characters are refused",
            await arefused(
                service.create_org(owner, "long", "x" * 201), OrgValidationError, "name"
            ),
        )
        check("nothing was written", await Organization.objects.using(db).count() == 0)
        org = await service.create_org(owner, "acme", "Acme")

        print("\n── Settings ──")
        check(
            "NaN is refused",
            await arefused(
                service.update_settings(owner, org, {"k": float("nan")}),
                OrgValidationError,
                "settings",
            ),
        )
        check(
            "a NUL in a value is refused",
            await arefused(
                service.update_settings(owner, org, {"k": "a\x00"}),
                OrgValidationError,
                "settings",
            ),
        )
        check(
            "an oversized value is refused",
            await arefused(
                service.update_settings(owner, org, {"k": "x" * 70000}),
                OrgValidationError,
                "settings",
            ),
        )
        saved = await service.update_settings(owner, org, {"k": 1.5})
        check("a JSON value is stored", saved.settings == {"k": 1.5})

        print("\n── Claims ──")
        check(
            "a 5000-digit claim misses",
            await lookup_membership(owner.id, "9" * 5000, db) is None,
        )
        check(
            "a 20-digit claim misses",
            await lookup_membership(owner.id, "9" * 20, db) is None,
        )
        check(
            "the real claim hits",
            (await lookup_membership(owner.id, str(org.id), db)).id == org.id,
        )

        print("\n── Invitation listings page in SQL ──")
        for n in range(5):
            await service.invite(owner, org, f"p{n}@example.test")
        first = await service.list_invites(owner, org, limit=2)
        rest = await service.list_invites(
            owner, org, limit=10, cursor=first.next_cursor
        )
        check("a page holds the limit", len(first.items) == 2)
        check(
            "the next page continues without overlap, and is the last",
            len(rest.items) == 3
            and rest.items[0].id < first.items[-1].id
            and rest.next_cursor is None,
        )
        check(
            "a limit outside the bound is refused",
            await arefused(
                service.list_invites(owner, org, limit=0), OrgValidationError, "limit"
            ),
        )

        print("\n── Operator verbs ──")
        root = await User.objects.create(
            username="root",
            email="root@example.test",
            password_hash="x",
            is_superuser=True,
        )
        stale = await service.invite(owner, org, "stale@example.test")
        await service.revoke_invite(owner, org, stale[0].id)
        check(
            "a member may not purge",
            await arefused(service.purge_invites(owner, timedelta(0)), Exception),
        )
        purged = await service.purge_invites(root, timedelta(0))
        check("the operator purges the withdrawn invitation", purged == 1)
        check(
            "…it is gone",
            await OrgInvite.objects.using(db).filter(id=stale[0].id).count() == 0,
        )
        heir = await User.objects.create(
            username="heir", email="heir@example.test", password_hash="x"
        )
        await service.add_member(owner, org, heir)
        moved = await service.transfer_ownership(root, org, heir, from_user=owner)
        check(
            "an operator moves ownership away from a named owner",
            moved.owner_user_id == heir.id,
        )
        await service.set_default(heir, org)
        rows = await ActivityEvent.objects.using(db).filter(verb="set_default").count()
        check("set_default writes an audit row", rows == 1)
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
