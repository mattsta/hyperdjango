"""The admin's add/change/delete land in the one activity trail, and its pages read it.

The admin kept its own change log (``hyper_audit_log``, ``AuditLog``) beside
the platform's activity trail and the RBAC trail: three tables, three actor
shapes, and an operator asking "what did user 42 do" had to read all of
them. The admin now records through ``hyperdjango.audit.record_activity``: the
event's verb is the admin action, its target the row (the model's admin slug
and the row's key), its actor the signed-in administrator (``via=session``,
name snapshotted), and ``detail`` holds the row's display text (``repr``)
and the field diff (``changes``), each value in its JSON form. The dashboard
widget, the object history page, the activity log and the RBAC overview read
``ActivityEvent``; the table comes from its model (``ensure_rbac_tables`` /
``hyper setup``) and a page render only reads it.

What this proves, against a live database:

* the history route is registered per model, and the history and dashboard
  templates read the event's fields (verb, created_at, actor_username, the
  diff in detail);
* ``hyper setup``'s registry maps ``hyper_activity_events`` to
  ``ActivityEvent``; before provisioning a dashboard render issues no DDL,
  reads the trail and leaves it absent; ``ensure_rbac_tables`` creates it
  with the text target key, the username snapshot and the (tenant, verb,
  time) index;
* an administrator's add, change and delete are three events on the row,
  newest first, attributed to the administrator by id, name and ``via``;
  the change carries its diff, a Decimal and a datetime as their JSON form;
  a write with no request is the system's; an action that is not add,
  change or delete records nothing; a broken database loses the entry but
  never raises into the admin action;
* the provisioned dashboard and the object history page render the events,
  and the render issues no DDL.

# hyper-test: db_isolated
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

from hyperdjango.admin import TEMPLATE_DASHBOARD, TEMPLATE_HISTORY, HyperAdmin
from hyperdjango.admin import _object_history as object_history
from hyperdjango.app import HyperApp
from hyperdjango.audit import ActivityEvent, ActorVia
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.models import Field, Model
from hyperdjango.query import _model_registry
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "hyper_activity_events"
DDL_PREFIXES = ("CREATE", "ALTER", "DROP")
SLUG = "histproduct"

#: The page request a rendered admin page is for: its form token is bound to it.
_PAGE = Request(method="GET", path="/admin/")

type _Row = dict[str, str | int | None]


class HistProduct(Model):
    """The model the admin registers; its table is never needed — the
    history is the trail's, keyed by the slug and the row's id."""

    class Meta:
        table = "hist_products"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=200)
    price: float = Field(ge=0.0, default=0.0)


class DDLRefused(RuntimeError):
    """A statement the read-only stand-in will not pass on."""


@dataclass(slots=True)
class _ReadOnlyDb:
    """Passes reads to the real database, records every statement, refuses DDL."""

    real: Database
    statements: list[str] = field(default_factory=list)

    def _record(self, sql: str) -> None:
        self.statements.append(sql)
        if sql.lstrip().upper().startswith(DDL_PREFIXES):
            raise DDLRefused(sql)

    async def query(self, sql: str, *args: int | str) -> list[_Row]:
        self._record(sql)
        return await self.real.query(sql, *args)

    async def query_one(self, sql: str, *args: int | str) -> _Row | None:
        self._record(sql)
        return await self.real.query_one(sql, *args)

    async def query_val(self, sql: str, *args: int | str) -> int | str | None:
        self._record(sql)
        return await self.real.query_val(sql, *args)

    async def execute(self, sql: str, *args: int | str) -> int:
        self._record(sql)
        return await self.real.execute(sql, *args)


@dataclass(slots=True)
class _Request:
    """What the admin reads off a request once its staff gate has passed."""

    _admin_user: dict[str, str | int | bool]
    path: str = "/admin/"
    # A rendered admin page mints its form token from the admin session cookie.
    cookies: dict[str, str] = field(default_factory=dict)


@dataclass(slots=True)
class _BrokenDb:
    """A database every statement fails on."""

    async def query(self, sql: str, *args: int | str) -> list[_Row]:
        raise RuntimeError("db broken")

    async def execute(self, sql: str, *args: int | str) -> int:
        raise RuntimeError("db broken")

    def in_transaction(self) -> bool:
        return False


async def _columns(db: Database) -> dict[str, str]:
    rows = await db.query(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = $1",
        TABLE,
    )
    return {str(r["column_name"]): str(r["data_type"]) for r in rows}


async def _indexes(db: Database) -> frozenset[str]:
    rows = await db.query(
        "SELECT indexname FROM pg_indexes "
        "WHERE schemaname = current_schema() AND tablename = $1",
        TABLE,
    )
    return frozenset(str(r["indexname"]) for r in rows)


async def _render_dashboard(
    db: Database, admin_user: dict[str, str | int | bool]
) -> tuple[int, str, _ReadOnlyDb]:
    recorder = _ReadOnlyDb(real=db)
    admin = HyperAdmin(HyperApp(title="activity-dashboard-read-only"), prefix="/admin")
    admin._get_db = lambda: recorder

    async def _staff(request: _Request) -> None:
        return None

    admin._require_staff_or_redirect = _staff
    response = await admin._dashboard(_Request(_admin_user=admin_user))
    return response.status, response.body.decode(), recorder


def _no_ddl(recorder: _ReadOnlyDb) -> bool:
    return not any(
        s.lstrip().upper().startswith(DDL_PREFIXES) for s in recorder.statements
    )


def test_routes_and_templates() -> None:
    app = HyperApp(title="History Test")
    admin = HyperAdmin(app, prefix="/hist", require_auth=False)
    admin.register(HistProduct, list_display=["name", "price"])
    routes = [(r.method, r.pattern) for r in app.router.routes()]
    check(
        "the history route is registered",
        ("GET", "/hist/histproduct/{id}/history/") in routes,
    )
    for needle in (
        "entry.verb",
        "entry.created_at",
        "entry.actor_username",
        "entry.detail.changes",
    ):
        check(f"the history template reads {needle}", needle in TEMPLATE_HISTORY)
    for needle in (
        "entry.verb",
        "entry.detail.repr",
        "entry.target_type",
        "entry.actor_username",
    ):
        check(f"the dashboard template reads {needle}", needle in TEMPLATE_DASHBOARD)


async def test_unprovisioned_dashboard(db: Database) -> None:
    check(
        "hyper setup's model registry maps hyper_activity_events to ActivityEvent",
        _model_registry.get(TABLE) is ActivityEvent,
        f"got {_model_registry.get(TABLE)!r}",
    )
    await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    status, _body, recorder = await _render_dashboard(db, {"is_staff": True})
    check("unprovisioned: the dashboard renders", status == 200, f"status={status}")
    check(
        "unprovisioned: the render issued no DDL",
        _no_ddl(recorder),
        repr(recorder.statements),
    )
    check(
        "unprovisioned: the render read the activity trail",
        any(TABLE in s for s in recorder.statements),
        repr(recorder.statements),
    )
    check("unprovisioned: the table is still absent", await _columns(db) == {})


async def test_provisioning(db: Database) -> None:
    await ensure_rbac_tables(db=db)
    columns = await _columns(db)
    check(
        "ensure_rbac_tables creates the trail with a text target key",
        columns.get("target_id") == "text",
        repr(columns.get("target_id")),
    )
    check(
        "... the actor's name snapshot",
        "actor_username" in columns,
        repr(sorted(columns)),
    )
    check(
        "... and the (tenant, verb, time) index the send-quota window reads",
        "idx_activity_tenant_verb" in await _indexes(db),
        repr(sorted(await _indexes(db))),
    )


async def test_admin_writes(db: Database, ada: User) -> None:
    app = HyperApp(title="History Test")
    admin = HyperAdmin(app, prefix="/hist", require_auth=False)
    app._db = db
    config = admin.register(HistProduct, list_display=["name", "price"])
    request = _Request(
        _admin_user={"id": ada.id, "username": ada.username, "is_staff": True}
    )

    await admin._audit_log("add", config, 1, "Widget", request=request)
    await admin._audit_log(
        "change",
        config,
        1,
        "Widget",
        changes={"price": {"old": 9, "new": 15}},
        request=request,
    )
    await admin._audit_log("delete", config, 1, "Widget", request=request)
    entries = await object_history(db, SLUG, 1)
    check(
        "add, change and delete are three events on the row, newest first",
        [e.verb for e in entries] == ["delete", "change", "add"],
        repr([e.verb for e in entries]),
    )
    check(
        "each targets the row by slug and key",
        all((e.target_type, e.target_id) == (SLUG, "1") for e in entries),
    )
    check(
        "each names the administrator by id, name and via",
        all(
            (e.actor_id, e.actor_username, e.via)
            == (ada.id, ada.username, ActorVia.SESSION)
            for e in entries
        ),
        repr([(e.actor_id, e.actor_username, e.via) for e in entries]),
    )
    check(
        "the row's display text is in detail", entries[2].detail == {"repr": "Widget"}
    )
    check(
        "the change carries its diff",
        entries[1].detail
        == {"repr": "Widget", "changes": {"price": {"old": 9, "new": 15}}},
        repr(entries[1].detail),
    )

    stamp = datetime(2026, 9, 25, 12, 30, tzinfo=UTC)
    await admin._audit_log(
        "change",
        config,
        2,
        "Gadget",
        changes={
            "price": {"old": Decimal("1.50"), "new": Decimal("2.25")},
            "seen_at": {"old": None, "new": stamp},
        },
    )
    (gadget,) = await object_history(db, SLUG, 2)
    check(
        "values JSON has no type for are recorded as their JSON form",
        gadget.detail["changes"]
        == {
            "price": {"old": "1.50", "new": "2.25"},
            "seen_at": {"old": None, "new": stamp.isoformat()},
        },
        repr(gadget.detail),
    )
    check(
        "a write with no request is the system's",
        gadget.actor_id is None and gadget.via is ActorVia.SYSTEM,
    )

    await admin._audit_log("view", config, 3, "Viewed", request=request)
    check(
        "an action that is not add/change/delete records nothing",
        await object_history(db, SLUG, 3) == [],
    )

    broken = HyperAdmin(HyperApp(title="broken"), prefix="/br", require_auth=False)
    broken.app._db = _BrokenDb()
    await broken._audit_log("add", config, 4, "lost")
    check("a broken database loses the entry and never raises into the action", True)

    status, body, recorder = await _render_dashboard(
        db, {"id": ada.id, "username": ada.username, "is_staff": True}
    )
    check("provisioned: the dashboard renders", status == 200, f"status={status}")
    check(
        "provisioned: the render issued no DDL",
        _no_ddl(recorder),
        repr(recorder.statements),
    )
    check("provisioned: the recorded event is on the page", "Gadget" in body)

    history = admin._render(
        TEMPLATE_HISTORY,
        {
            **admin._base_context(_PAGE),
            "title": "History: Widget",
            "model_name": "HistProduct",
            "slug": SLUG,
            "pk": 1,
            "object_repr": "Widget",
            "entries": entries,
        },
        request=_PAGE,
    )
    check("the history page shows the administrator", ada.username in history)
    check(
        "... Created, Changed, Deleted",
        all(w in history for w in ("Created", "Changed", "Deleted")),
    )
    check("... each changed field as old to new", "price: 9 &rarr; 15" in history)
    empty = admin._render(
        TEMPLATE_HISTORY,
        {
            **admin._base_context(_PAGE),
            "slug": SLUG,
            "pk": 9,
            "object_repr": "x",
            "entries": [],
        },
        request=_PAGE,
    )
    check("an empty history says so", "No history" in empty)


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        test_routes_and_templates()
        await test_unprovisioned_dashboard(db)
        await test_provisioning(db)
        ada = await User(username="hist-ada", email="ada@example.test").save()
        await test_admin_writes(db, ada)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
