"""An application puts its per-account rows on the platform's user page.

# hyper-test: db_isolated

What was wrong
--------------
``HyperAdmin.register_auth_models()`` registered the platform's user page with
its own two inlines (role and permission grants) and took no arguments, so an
application whose accounts are platform users had no way to show what IT keeps
about an account there. Content Hub registered its ``UserProfile`` as a model
of its own: an operator editing a person went to one page for the account and
another, found by user id, for the profile. And nothing stopped an inline from
offering a second row of a one-to-one profile, which could only end in the
UNIQUE key's failure halfway through a save.

What the fix is
---------------
``register_auth_models(user_inlines=[InlineConfig(...)])``. Each inline must
have a foreign key to ``hyper_users`` (given or detected) and may not be one of
the platform's account or RBAC tables; a one-to-one key caps it at one row. A
capped inline offers no empty row once it is full, and a save that would pass
the cap is refused before anything is written. Every inline, on any page,
obeys its model's ``Meta.write_authority``: a whole-table authority needs a
writer (as before), and a column-scoped one may not have its owned columns on
the inline's generic form.

What this proves, by outcome
----------------------------
The user page carries the application's inlines after the platform's, keyed on
their foreign key, the one-to-one one capped at one, and so is one whose
primary key is its foreign key to the account (a profile keyed by the account
id), without the application having to say ``max_num=1``. The page carries an
application's ``user_actions`` after its own, and refuses one reusing a name
it already carries. An inline with no key to
``hyper_users``, one over a platform RBAC table and one showing columns another
service owns are refused at registration, by name. On a live table: a user
with no profile is offered one row, filling it creates the profile, the form
then offers none, a save adding a second is refused and writes nothing, an
edit of the existing row lands, and a many-row inline keeps offering rows.

Measured peak RSS: 162 MB (run JSON ``peak_rss_mb``).
"""

import asyncio

from hyperdjango.admin import AdminWriteRefused, HyperAdmin, InlineConfig
from hyperdjango.admin.fields import Action
from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User, UserGroup, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    OneToOneField,
    create_table_for_model,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.write_authority import WriteAuthority

DB_URL = isolated_database_url()


class AuiProfile(TimestampMixin, Model):
    class Meta:
        table = "aui_profiles"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = OneToOneField(User, on_delete="CASCADE")
    display_name: str = Field(default="")
    bio: str = Field(default="")


class AuiKeyedProfile(TimestampMixin, Model):
    """A profile whose primary key IS the account's id."""

    class Meta:
        table = "aui_keyed_profiles"

    id: int = Field(primary_key=True, foreign_key=User, on_delete="CASCADE")
    display_name: str = Field(default="")


class AuiNote(TimestampMixin, Model):
    class Meta:
        table = "aui_notes"

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    text: str = Field(default="")


class AuiLoose(TimestampMixin, Model):
    """A model with no key to hyper_users."""

    class Meta:
        table = "aui_loose"

    id: int = Field(primary_key=True, auto=True)
    text: str = Field(default="")


class AuiScored(TimestampMixin, Model):
    """A per-account row one of whose columns another service owns."""

    class Meta:
        table = "aui_scored"
        write_authority = WriteAuthority(
            services=("scripts.test_admin_user_inlines.Scorer",),
            columns=frozenset({"score"}),
        )

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    label: str = Field(default="")
    score: int = Field(default=0, editable=False)


def _admin() -> HyperAdmin:
    return HyperAdmin(HyperApp(), prefix="/aui-admin", require_auth=False)


def _refused(inline: InlineConfig) -> str:
    try:
        _admin().register_auth_models(user_inlines=[inline])
    except ValueError as exc:
        return str(exc)
    return ""


def test_registration() -> None:
    print("[a] the user page carries the application's inlines")
    admin = _admin()
    admin.register_auth_models(
        user_inlines=[
            InlineConfig(model_class=AuiProfile, fields=["display_name", "bio"]),
            InlineConfig(model_class=AuiNote, fields=["text"]),
        ]
    )
    inlines = admin._models["users"].inlines
    names = [i.model_class.__name__ for i in inlines]
    check(
        "after the platform's own",
        names[-2:] == ["AuiProfile", "AuiNote"] and len(names) == 4,
        names,
    )
    profile, note = inlines[-2], inlines[-1]
    check("keyed on their foreign key", profile.fk_field == note.fk_field == "user_id")
    check("the one-to-one one capped at a row", profile.max_num == 1)
    check("a many-row one uncapped", note.max_num is None)
    keyed_admin = _admin()
    keyed_admin.register_auth_models(
        user_inlines=[
            InlineConfig(
                model_class=AuiKeyedProfile, fk_field="id", fields=["display_name"]
            )
        ]
    )
    keyed = keyed_admin._models["users"].inlines[-1]
    check(
        "a profile keyed BY the account's id (primary key = foreign key) "
        "capped at a row without saying so",
        keyed.fk_field == "id" and keyed.max_num == 1,
        f"{keyed.fk_field} {keyed.max_num}",
    )

    print("[a2] the user page carries the application's actions")

    async def flag(config, request, selected_ids):
        return f"flagged {len(selected_ids)}"

    acting = _admin()
    acting.register_auth_models(user_actions=[Action("flag", "Flag", flag)])
    names = [a.name for a in acting._models["users"].actions]
    check(
        "after the platform's own",
        "flag" in names
        and "deactivate" in names
        and names.index("flag") > names.index("deactivate"),
        names,
    )
    try:
        _admin().register_auth_models(user_actions=[Action("deactivate", "Mine", flag)])
        clash = ""
    except ValueError as exc:
        clash = str(exc)
    check(
        "an action reusing a name the page already carries is refused by name",
        "deactivate" in clash,
        clash,
    )

    print("[b] what is refused, by name")
    why = _refused(InlineConfig(model_class=AuiLoose))
    check(
        "an inline with no key to hyper_users",
        "AuiLoose" in why and "hyper_users" in why,
        why,
    )
    why = _refused(InlineConfig(model_class=UserGroup, fields=["group_id"]))
    check("an inline over a platform RBAC table", "UserGroup" in why, why)
    why = _refused(InlineConfig(model_class=AuiScored))
    check(
        "an inline showing a column another service owns",
        "score" in why and "Scorer" in why,
        why,
    )
    why = _refused(InlineConfig(model_class=AuiScored, fields=["label"]))
    check("the same inline showing only its own columns is not", why == "", why)


def _empty_rows(ctx: list[dict], name: str) -> int:
    return next(len(i["empty_rows"]) for i in ctx if i["name"] == name)


async def test_live_rows(db: Database) -> None:
    print("[c] on a live table")
    admin = _admin()
    admin.register_auth_models(
        user_inlines=[
            InlineConfig(model_class=AuiProfile, fields=["display_name", "bio"]),
            InlineConfig(model_class=AuiNote, fields=["text"], extra=2),
        ]
    )
    config = admin._models["users"]
    user = User(username="aui-person", email="aui@x.test")
    user.set_password("violet-harbour-lantern-47")
    await user.save(db=db)

    ctx = await admin._build_inline_context(config, parent_pk=user.id)
    check(
        "a user with no profile is offered one row", _empty_rows(ctx, "AuiProfile") == 1
    )

    async with db.transaction():
        await admin._save_inlines(
            config,
            user.id,
            {
                "inline_auiprofile-new-0-display_name": "Ada",
                "inline_auiprofile-new-0-bio": "writes",
                "inline_auinote-new-0-text": "first",
                "inline_auinote-new-1-text": "second",
            },
            None,
        )
    profiles = await AuiProfile.objects.using(db).filter(user_id=user.id).all()
    check(
        "filling it creates the account's profile",
        len(profiles) == 1 and profiles[0].display_name == "Ada",
        [p.display_name for p in profiles],
    )
    notes = await AuiNote.objects.using(db).filter(user_id=user.id).count()
    check("and a many-row inline takes several", notes == 2, notes)

    ctx = await admin._build_inline_context(config, parent_pk=user.id)
    check("the full profile inline offers no row", _empty_rows(ctx, "AuiProfile") == 0)
    check("the many-row inline still does", _empty_rows(ctx, "AuiNote") == 2)

    refused: AdminWriteRefused | None = None
    try:
        async with db.transaction():
            await admin._save_inlines(
                config,
                user.id,
                {
                    "inline_auiprofile-0-id": str(profiles[0].id),
                    "inline_auiprofile-0-display_name": "Ada L",
                    "inline_auiprofile-0-bio": "writes",
                    "inline_auiprofile-new-0-display_name": "Second",
                    "inline_auiprofile-new-0-bio": "",
                },
                None,
            )
    except AdminWriteRefused as exc:
        refused = exc
    check(
        "a save adding a second profile is refused",
        refused is not None and refused.status == 400,
        repr(refused),
    )
    after = await AuiProfile.objects.using(db).filter(user_id=user.id).all()
    check(
        "and writes nothing, not even the edit beside it",
        [p.display_name for p in after] == ["Ada"],
        [p.display_name for p in after],
    )

    async with db.transaction():
        await admin._save_inlines(
            config,
            user.id,
            {
                "inline_auiprofile-0-id": str(profiles[0].id),
                "inline_auiprofile-0-display_name": "Ada L",
                "inline_auiprofile-0-bio": "writes",
            },
            None,
        )
    edited = await AuiProfile.objects.using(db).filter(user_id=user.id).first()
    check(
        "an edit of the row lands", edited.display_name == "Ada L", edited.display_name
    )


async def run() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db)
        for model in (AuiProfile, AuiNote):
            await create_table_for_model(model, db=db, drop=True)
        test_registration()
        await test_live_rows(db)
        for model in (AuiProfile, AuiNote):
            await db.execute(f"DROP TABLE IF EXISTS {model._meta.table}")
    finally:
        set_db(None)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
