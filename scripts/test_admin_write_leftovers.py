"""Admin writes: the actor, the tenant and the many-to-many selection.

(b) Who a hypernews admin action records. Its moderation actions once read
the actor from ``get_uid(request)`` — the request's SITE user — and an admin
request is authenticated by the admin's own session, not the site's: with no
site user on it, every ban, mute, warning and unban went into the timeline
with actor 0, nobody. The platform user page now carries the timeline
actions (``make_timeline_actions``), which read ``acting_admin_id(request)``,
the administrator the admin session names.

(c) The tenant an admin add writes. The add form's values went to the model's
save, whose ``pre_save`` ownership receiver forces ``tenant_id`` onto the
active tenant, but the same values — a forged ``tenant_id`` in them — went
unforced to a write authority's ``add``, the audit line and the ``on_add``
hook. The add handler now forces the column on the values themselves, after
the save hooks, as "save as new" already did.

(d) How the admin writes a many-to-many selection. ``_save_m2m_data`` issued
its own ``DELETE``/``INSERT`` against the junction: an id naming no row, or a
row of another tenant the target's queryset would never return, was linked
all the same. The selection is now the relation manager's ``set()``, on the
source row and the targets read through their models' querysets, inside the
admin's transaction; an id that names no row the target's queryset returns
refuses the form by name, writing nothing.

What this proves: a hypernews ban records the admin session's user as its
actor; an add in tenant 7 with a forged ``tenant_id`` of 999 creates the row
in 7 and hands 7 to the hook; a selection is set exactly (and replaced on
edit); a missing id and another tenant's row are both refused with the
article and junction untouched.

Measured peak RSS: 172 MB.

# hyper-test: db_isolated
"""

import asyncio
import os
from dataclasses import dataclass, field
from typing import ClassVar

from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
os.environ["DATABASE_URL"] = DB_URL

from hyperdjango.admin import HyperAdmin  # noqa: E402 — after DATABASE_URL
from hyperdjango.app import HyperApp  # noqa: E402
from hyperdjango.audit import ActivityEvent  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import (  # noqa: E402
    Field,
    ManyToManyField,
    Model,
    create_table_for_model,
)
from hyperdjango.tenancy import TenantMixin, tenant_context  # noqa: E402
from hyperdjango.timeline import StatusEvent  # noqa: E402
from services.hypernews.app import admin as hn_admin  # noqa: E402
from services.hypernews.models import Member  # noqa: E402

ADMIN_ID = 4242


class LwNote(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "lw_notes"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")


class LwTag(TenantMixin, TimestampMixin, Model):
    class Meta:
        table = "lw_tags"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


class LwArticle(TimestampMixin, Model):
    class Meta:
        table = "lw_articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="")
    tags: ClassVar = ManyToManyField(LwTag)


@dataclass
class AdminPost:
    """An authenticated admin POST, as the admin's handlers read one."""

    admin: HyperAdmin
    form_data: dict[str, list[str]]
    permissions: set[str]
    path: str = "/admin/"
    path_params: dict[str, str] = field(default_factory=dict)
    method: str = "POST"
    GET: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    cookies: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    user: None = None

    def __post_init__(self) -> None:
        self._admin_user = {
            "id": ADMIN_ID,
            "user_id": ADMIN_ID,
            "username": "admin",
            "is_staff": True,
            "is_superuser": False,
            "_permissions": self.permissions,
        }
        self._form = dict(self.form_data)
        self._form["_csrf_token"] = [self.admin._generate_csrf_token(self)]

    async def form(self) -> dict[str, list[str]]:
        return self._form


async def test_hypernews_actor(db: Database) -> None:
    print("[b] a hypernews admin ban records the admin session's user")
    user = await User(username="target").save()
    await Member(id=user.id).save()
    config = hn_admin._models["users"]  # the platform user page carries moderation
    ban = next(a for a in config.actions if a.name == "set_banned")
    admin = HyperAdmin(HyperApp(title="lw-hn"), prefix="/admin", require_auth=True)
    request = AdminPost(admin, {}, set())
    await ban.handler(config, request, [str(user.id)])
    event = (
        await StatusEvent.objects.filter(
            entity_type="user", entity_id=user.id, status="banned"
        )
        .values("actor_id")
        .first()
    )
    check(
        "the ban's actor is the administrator",
        event is not None and event["actor_id"] == ADMIN_ID,
        event,
    )


async def test_tenant_add(db: Database) -> None:
    print("[c] an admin add in a tenant writes that tenant, whatever the form says")
    admin = HyperAdmin(HyperApp(title="lw-tenant"), prefix="/admin", require_auth=True)
    seen: list[dict[str, str | int]] = []

    async def on_add(request, values, pk) -> None:
        seen.append(dict(values))

    config = admin.register(LwNote, on_add=on_add)
    handler = admin._make_add_handler(config)
    perms = {f"add_{config.slug}", f"view_{config.slug}"}
    with tenant_context(7):
        response = await handler(
            AdminPost(admin, {"title": ["forged"], "tenant_id": ["999"]}, perms)
        )
    check("the add succeeds", response.status == 302, response.status)
    stored = await db.query_val("SELECT tenant_id FROM lw_notes WHERE title = 'forged'")
    check("the row is in the active tenant", stored == 7, stored)
    check(
        "the on_add hook is handed the active tenant",
        len(seen) == 1 and seen[0]["tenant_id"] == 7,
        seen,
    )


async def links(db: Database, article_id: int) -> list[int]:
    desc = LwArticle.tags
    rows = await db.query(
        f"SELECT {desc._target_col} AS t FROM {desc._junction_table} "  # noqa: S608 — model-derived names
        f"WHERE {desc._source_col} = $1 ORDER BY 1",
        article_id,
    )
    return [r["t"] for r in rows]


async def test_m2m_through_manager(db: Database) -> None:
    print("[d] the admin's M2M selection is the relation's set()")
    with tenant_context(7):
        mine = [(await LwTag(name=n).save()).id for n in ("a", "b")]
    with tenant_context(8):
        theirs = (await LwTag(name="other").save()).id
    admin = HyperAdmin(HyperApp(title="lw-m2m"), prefix="/admin", require_auth=True)
    config = admin.register(LwArticle, filter_horizontal=["tags"])
    add = admin._make_add_handler(config)
    edit = admin._make_edit_handler(config)
    perms = {f"add_{config.slug}", f"change_{config.slug}", f"view_{config.slug}"}

    async def articles() -> int:
        return await db.query_val("SELECT COUNT(*) FROM lw_articles")

    with tenant_context(7):
        before = await articles()
        refused = await add(
            AdminPost(
                admin,
                {"title": ["x"], "m2m_tags": [str(mine[0]), "999999"]},
                perms,
            )
        )
        check(
            "an id naming no row refuses the form",
            refused.status == 400 and await articles() == before,
            refused.status,
        )
        refused = await add(
            AdminPost(
                admin,
                {"title": ["x"], "m2m_tags": [str(mine[0]), str(theirs)]},
                perms,
            )
        )
        check(
            "another tenant's row refuses the form",
            refused.status == 400 and await articles() == before,
            refused.status,
        )
        created = await add(
            AdminPost(
                admin, {"title": ["ok"], "m2m_tags": [str(t) for t in mine]}, perms
            )
        )
        check("a selection of visible rows is saved", created.status == 302)
        article = await db.query_val("SELECT id FROM lw_articles WHERE title = 'ok'")
        check(
            "the junction holds exactly the selection",
            await links(db, article) == sorted(mine),
            await links(db, article),
        )
        changed = await edit(
            AdminPost(
                admin,
                {"title": ["ok"], "m2m_tags": [str(mine[1])]},
                perms,
                path_params={"id": str(article)},
            )
        )
        check("an edit's selection is saved", changed.status == 302, changed.status)
        check(
            "and replaces the one before it",
            await links(db, article) == [mine[1]],
            await links(db, article),
        )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        for model in (User, Member, StatusEvent, LwNote, LwTag, LwArticle):
            await create_table_for_model(model, db=db, drop=True)
        await create_table_for_model(ActivityEvent, db=db)
        await db.execute(f"DROP TABLE IF EXISTS {LwArticle.tags._junction_table}")
        await db.execute(LwArticle.tags.create_table_sql)
        await test_hypernews_actor(db)
        await test_tenant_add(db)
        await test_m2m_through_manager(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
