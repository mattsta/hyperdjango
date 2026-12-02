"""A profile row beside the platform account: one shape, found by one call.

# hyper-test: db_isolated

What was wrong
--------------
Every service that moved onto platform accounts grew a model for its own data
about a person — rest_api ``AuthorProfile``, content_hub ``UserProfile``,
hyperticket ``MemberProfile`` — each with its own spelling of the key to
``hyper_users`` (a unique FK, a ``OneToOneField``, an indexed FK plus a
composite unique index), its own "read it, and create it if it is missing"
code at each call site, and no way to show it on the platform's user page in
the admin. Nine more services were about to write the same thing.

What the fix is
---------------
``hyperdjango.auth.profiles``: ``ProfileMixin`` (``user_id`` a unique,
cascading FK to ``hyper_users``, plus ``TimestampMixin``) and
``OrgProfileMixin`` (an indexed cascading FK, for a ``TenantMixin`` model that
declares its own ``(tenant_id, user_id)`` unique index); ``register_profile``
names a profile model to the platform; ``profile_for(request | user | id)``
reads it in one query — creating a ``ProfileMixin`` row on first use, settled
by the unique key when two first uses race — and remembers it on the request;
``profile_inlines()`` hands every registered profile to
``HyperAdmin.register_auth_models(user_inlines=...)`` for the user page.

What this proves, by outcome
----------------------------
The generated DDL makes ``user_id`` unique and cascading to ``hyper_users``.
``profile_for`` creates the row once, returns the same row after, and two
racing first uses leave one row. On a request the second call returns the row
the first read even after the table changed underneath; a new request reads
again. An anonymous request has no profile. Deleting the account deletes the
profile. A model that is not a profile is refused by ``register_profile``, a
second registration of the same model is a no-op and a different one for the
same table is refused. An organization profile is None outside the
organization that holds it. The admin's user page carries the profile inline
(one row, not deletable) and the application's own inline after it.
An ``AccountProfileMixin`` profile (keyed BY the account: hypernews's member
record, whose moderation timeline must be in the account's id space) has the
account as its cascading primary key, is created once with the account's id,
goes with the account, and is inline as one row keyed by ``id``.

Measured peak RSS: 163 MB (run JSON ``peak_rss_mb``).
"""

import asyncio

from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import InlineConfig
from hyperdjango.app import HyperApp
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.profiles import (
    AccountProfileMixin,
    OrgProfileMixin,
    ProfileMixin,
    profile_for,
    profile_inlines,
    register_profile,
    registered_profiles,
)
from hyperdjango.auth.user import SessionUser, User, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.request import Request
from hyperdjango.tenancy import TenantMixin, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
PASSWORD = "violet-harbour-lantern-47"


class TpProfile(ProfileMixin, Model):
    class Meta:
        table = "tp_profiles"

    id: int = Field(primary_key=True, auto=True)
    display_name: str = Field(default="")


class TpOrgProfile(TenantMixin, OrgProfileMixin, Model):
    class Meta:
        table = "tp_org_profiles"
        indexes = [Index(fields=("tenant_id", "user_id"), unique=True)]

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


class TpNote(TimestampMixin, Model):
    """An application row keyed by the account, for the admin inline hook."""

    class Meta:
        table = "tp_notes"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    text: str = Field(default="")


class TpAccountProfile(AccountProfileMixin, Model):
    """A profile keyed BY the account: its primary key is the account id."""

    class Meta:
        table = "tp_account_profiles"

    karma: int = Field(default=0)


class NotAProfile(TimestampMixin, Model):
    class Meta:
        table = "tp_not_a_profile"

    id: int = Field(primary_key=True, auto=True)


def _request(user: SessionUser | None) -> Request:
    request = Request(method="GET", path="/me")
    request.user = user
    return request


def _ddl() -> None:
    ddl = " ".join(generate_ddl_for_model(TpProfile))
    check(
        "user_id is a unique key cascading from hyper_users",
        '"user_id" INTEGER NOT NULL UNIQUE REFERENCES "hyper_users"("id") ON DELETE CASCADE'
        in ddl,
        ddl,
    )
    check("the mixin brings timestamps", "created_at" in ddl and "updated_at" in ddl)


def _registry() -> None:
    register_profile(TpProfile)
    register_profile(TpProfile)
    held = [r for r in registered_profiles() if r.model is TpProfile]
    check("a second registration of the same model is a no-op", len(held) == 1)
    try:
        register_profile(NotAProfile)
        refused_plain = False
    except TypeError:
        refused_plain = True
    check("a model that is not a profile is refused", refused_plain)
    try:
        register_profile(TpProfile, admin_inline=False)
        refused_twin = False
    except ValueError:
        refused_twin = True
    check("a different registration for the same table is refused", refused_twin)
    register_profile(TpOrgProfile, admin_fields=("title",))


async def _profiles(db: Database) -> None:
    checker = PermissionChecker(db)
    ann = await checker.create_user("tp_ann", PASSWORD)
    bob = await checker.create_user("tp_bob", PASSWORD)

    first = await profile_for(ann.id)
    check(
        "a profile is created on first use",
        first is not None and first.user_id == ann.id,
    )
    again = await profile_for(ann)
    check(
        "and the same row is returned after", again is not None and again.id == first.id
    )

    raced = await asyncio.gather(*(profile_for(bob.id) for _ in range(4)))
    rows = await TpProfile.objects.filter(user_id=bob.id).count()
    check("racing first uses leave one row", rows == 1, str(rows))
    check("and all return it", len({p.id for p in raced}) == 1)

    session_ann = SessionUser({"id": ann.id, "username": "tp_ann"})
    request = _request(session_ann)
    held = await profile_for(request)
    await TpProfile.objects.filter(user_id=ann.id).update(display_name="changed")
    cached = await profile_for(request)
    check(
        "a request reads its profile once", cached is held and cached.display_name == ""
    )
    fresh = await profile_for(_request(session_ann))
    check(
        "a new request reads again",
        fresh is not None and fresh.display_name == "changed",
    )
    check(
        "an anonymous request has no profile", await profile_for(_request(None)) is None
    )

    await User.objects.filter(id=ann.id).delete()
    remaining = await TpProfile.objects.filter(user_id=ann.id).count()
    check("deleting the account deletes its profile", remaining == 0, str(remaining))

    outside = await profile_for(bob.id, TpOrgProfile)
    check("an organization profile is None where none is held", outside is None)
    with tenant_context(7):
        await TpOrgProfile.objects.create(user_id=bob.id, title="lead")
        inside = await profile_for(bob.id, TpOrgProfile)
        check(
            "and found in the organization that holds it",
            inside is not None and inside.title == "lead",
        )
    with tenant_context(8):
        other = await profile_for(bob.id, TpOrgProfile)
        check("and not in another organization", other is None)


def _admin() -> None:
    admin = HyperAdmin(HyperApp(title="tp"), prefix="/tp-admin", require_auth=False)
    admin.register_auth_models(
        user_inlines=[
            *profile_inlines(),
            InlineConfig(model_class=TpNote, fields=["text"]),
        ]
    )
    inlines = admin._models["users"].inlines
    models = [inline.model_class for inline in inlines]
    check("the profile is inline on the user page", TpProfile in models, str(models))
    profile_inline = inlines[models.index(TpProfile)]
    check(
        "as one row that is not deleted on its own",
        profile_inline.max_num == 1 and not profile_inline.can_delete,
    )
    check("keyed by user_id", profile_inline.fk_field == "user_id")
    org_inline = inlines[models.index(TpOrgProfile)]
    check(
        "an organization profile shows one row per organization",
        org_inline.max_num is None and org_inline.fields == ["title"],
    )
    check(
        "the application's own inline follows",
        models[-1] is TpNote,
        str(models),
    )


async def _account_profiles(db: Database) -> None:
    ddl = " ".join(generate_ddl_for_model(TpAccountProfile))
    check(
        "an account-keyed profile's primary key is the account, cascading",
        '"id" INTEGER PRIMARY KEY REFERENCES "hyper_users"("id") ON DELETE CASCADE'
        in ddl,
        ddl,
    )
    register_profile(TpAccountProfile)
    carl = await PermissionChecker(db).create_user("tp_carl", PASSWORD)
    first = await profile_for(carl.id, TpAccountProfile)
    check(
        "it is created on first use, with the account's id as its own",
        first is not None and first.id == carl.id,
    )
    again = await profile_for(carl, TpAccountProfile)
    rows = await TpAccountProfile.objects.filter(id=carl.id).count()
    check("and the same one row after", again is not None and rows == 1, str(rows))
    await User.objects.filter(id=carl.id).delete()
    left = await TpAccountProfile.objects.filter(id=carl.id).count()
    check("deleting the account deletes it", left == 0, str(left))
    admin = HyperAdmin(HyperApp(title="tp-acct"), prefix="/tp-acct", require_auth=False)
    admin.register_auth_models(user_inlines=profile_inlines())
    inline = next(
        i for i in admin._models["users"].inlines if i.model_class is TpAccountProfile
    )
    check(
        "inline on the user page as one row keyed by id",
        inline.fk_field == "id" and inline.max_num == 1 and not inline.can_delete,
        f"{inline.fk_field} {inline.max_num} {inline.can_delete}",
    )


async def main() -> bool:
    db = Database(DB_URL, max_size=8)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db)
        for model in (TpProfile, TpOrgProfile, TpNote, TpAccountProfile):
            await create_table_for_model(model, db=db, drop=True)
        _ddl()
        _registry()
        await _profiles(db)
        _admin()
        await _account_profiles(db)
    finally:
        set_db(None)
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
