# hyper-test: db_isolated
"""The status-timeline admin actions run, on the rows the operator selected.

What was wrong. HyperAdmin awaits a bulk action as ``handler(config, request,
selected_ids)``. Every handler ``hyperdjango.timeline_admin`` registers — the
"Expire overdue events" and "Clean up events older than 90 days" actions on
the status-event list, and the set/clear actions ``make_timeline_actions``
builds for a timeline model — was declared with four parameters
``(admin_instance, model_config, selected_ids, request)``, so every POST of
one raised TypeError and answered 500. Had it run, it would have ignored the
selection: ``expire_overdue()`` and ``cleanup(days=90)`` swept the whole
table, every tenant's ban history included, and the set/clear handlers read
the actor from ``request.user`` rather than the signed-in administrator.
Nothing checked a handler's shape when an ``Action`` was built.

What the fix is. The handlers take the shape the admin calls;
``TimelineManager.expire_overdue(ids=)`` and ``cleanup(days, ids=)`` scope the
sweep to a selection; the set/clear handlers attribute the write to the
administrator (``acting_admin_id``). ``Action`` refuses, when it is built, a
handler that is not a coroutine function callable as ``(config, request,
selected_ids)``.

What this proves, against a real database over HTTP as a superuser: the
expire action ends exactly the selected overdue event and leaves the
unselected one open; the cleanup action deletes exactly the selected old
ended event and keeps the unselected one; a set action made by
``make_timeline_actions`` records the status with the administrator as actor;
and an ``Action`` with a four-parameter handler or a plain function is
refused at construction.

Run: uv run hyper-test timeline_admin_actions
"""

import asyncio
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.admin.fields import Action
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.native._crypto import sign_data
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import StatusEvent, StatusTimelineMixin, get_timeline
from hyperdjango.timeline_admin import make_timeline_actions, register_timeline_admin

DB_URL = isolated_database_url()

SECRET = "timeline-admin-actions-secret-0123456789"
PASSWORD = "timeline-admin-actions-password"
FORM = {"content-type": "application/x-www-form-urlencoded"}


class TlaGadget(StatusTimelineMixin, TimestampMixin, Model):
    class Meta:
        table = "tla_gadgets"

    class TimelineConfig:
        entity_type = "tla_gadget"
        categories = {"moderation": ["banned", "muted"]}

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(default="")


async def plant_event(
    db: Database,
    entity_id: int,
    *,
    started: datetime,
    expires: datetime | None = None,
    ended: datetime | None = None,
) -> int:
    """A status event as the table holds one, written directly: the states
    under test (overdue, ended long ago) are ones no writer makes now."""
    return await db.query_val(
        "INSERT INTO hyper_status_events (entity_type, entity_id, category, "
        "status, started_at, expires_at, ended_at, reason, end_reason, detail, "
        "tenant_id) VALUES ('tla_gadget', $1, 'moderation', 'muted', $2, $3, $4, "
        "'', '', '{}'::jsonb, 0) RETURNING id",
        entity_id,
        started,
        expires,
        ended,
    )


async def event(db: Database, event_id: int) -> dict[str, object] | None:
    row = await db.query_one(
        "SELECT id, ended_at, end_reason, actor_id, status FROM "
        "hyper_status_events WHERE id = $1",
        event_id,
    )
    return None if row is None else dict(row)


async def run_tests() -> None:
    db = Database(DB_URL, max_size=6)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        for model in (StatusEvent, TlaGadget):
            await create_table_for_model(model, db=db, drop=True)
        checker = PermissionChecker(db)
        root = await checker.create_user("tla-root", PASSWORD, is_superuser=True)
        await checker.set_global_role(root.id, "staff", True)

        app = HyperApp(title="timeline-admin-actions", debug=False)
        admin = HyperAdmin(app, prefix="/admin", secret_key=SECRET)
        register_timeline_admin(admin)
        admin.register(
            TlaGadget,
            slug="tla-gadgets",
            actions=make_timeline_actions(TlaGadget, "moderation", ["banned"]),
        )
        client = TestClient(app)
        client.post(
            "/admin/login/",
            data=f"username={root.username}&password={PASSWORD}",
            headers=FORM,
        )
        csrf = sign_data(
            f"csrf:{client._cookies.get(ADMIN_SESSION_COOKIE, '')}", SECRET
        )

        def act(slug: str, action: str, ids: list[int]):
            body = [("_csrf_token", csrf), ("_action", action)]
            body.extend(("_selected", str(i)) for i in ids)
            return client.post(f"/admin/{slug}/", data=urlencode(body), headers=FORM)

        now = datetime.now(UTC)

        print("\n── expire overdue: the selection only ──")
        overdue_a = await plant_event(
            db, 1, started=now - timedelta(days=2), expires=now - timedelta(days=1)
        )
        overdue_b = await plant_event(
            db, 2, started=now - timedelta(days=2), expires=now - timedelta(days=1)
        )
        resp = act("status-events", "expire_overdue", [overdue_a])
        a, b = await event(db, overdue_a), await event(db, overdue_b)
        check(
            "the action answers with a redirect, not a 500",
            resp.status == 302,
            f"{resp.status} {resp.text()[:200]}",
        )
        check(
            "the selected overdue event is ended as expired",
            a is not None
            and a["ended_at"] is not None
            and a["end_reason"] == "expired",
            f"{a}",
        )
        check(
            "the unselected overdue event is still open",
            b is not None and b["ended_at"] is None,
            f"{b}",
        )

        print("\n── clean up old events: the selection only ──")
        old_c = await plant_event(
            db, 3, started=now - timedelta(days=200), ended=now - timedelta(days=120)
        )
        old_d = await plant_event(
            db, 4, started=now - timedelta(days=200), ended=now - timedelta(days=120)
        )
        resp = act("status-events", "cleanup_old", [old_c])
        check(
            "the cleanup action answers with a redirect, not a 500",
            resp.status == 302,
            f"{resp.status} {resp.text()[:200]}",
        )
        check("the selected old event is deleted", await event(db, old_c) is None)
        check(
            "the unselected old event is kept",
            await event(db, old_d) is not None,
        )

        print("\n── make_timeline_actions: set a status, attributed ──")
        gadget = TlaGadget(name="g")
        await gadget.save(db=db)
        resp = act("tla-gadgets", "set_banned", [gadget.id])
        current = await get_timeline().current_status(
            "tla_gadget", gadget.id, "moderation", db=db
        )
        check(
            "the set action answers with a redirect, not a 500",
            resp.status == 302,
            f"{resp.status} {resp.text()[:200]}",
        )
        check(
            "the status is recorded with the administrator as its actor",
            current is not None
            and current.status == "banned"
            and current.actor_id == root.id,
            f"{current}",
        )

        print("\n── an Action refuses a handler the admin cannot call ──")

        async def four(admin_instance, model_config, selected_ids, request) -> str:
            return ""

        def plain(config, request, selected_ids) -> str:
            return ""

        for label, handler in (("four parameters", four), ("a plain function", plain)):
            try:
                Action(name="bad", label="Bad", handler=handler)
                refused = False
            except TypeError:
                refused = True
            check(f"a handler with {label} is refused at construction", refused)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
