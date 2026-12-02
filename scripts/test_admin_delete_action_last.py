# hyper-test: db_isolated
"""The admin offers its destructive bulk action last, not first.

``HyperAdmin.register`` gives every model the built-in "Delete selected" action
when the application has not declared one itself, and it inserted it at
position 0 — ahead of everything the application DID declare. The bulk-action
menu on a changelist is rendered in that order, so the first entry in the
dropdown on every admin page in every application built on this framework was
the one irreversible action with no undo. It is also the entry a keyboard
reaches first, and the one a mis-click lands on. The safe actions an operator
is far more likely to want — deactivate, suspend, revoke, approve — were all
below it.

One application worked around it by declaring the built-in delete action
itself, explicitly last, which satisfied the "does this model already have
one?" check and put it at the bottom. That fixed one admin's three pages and
left the default wrong for everyone else. The insertion is now an append, so
the destructive action is last by default everywhere and no application has to
know to ask; a model that declares the delete action itself still keeps the
position it chose.

What this proves: a model registered with two custom actions and no delete
action of its own gets one, and it is the LAST entry both in the registered
configuration and in the options the rendered changelist actually offers an
administrator. A model that declares the delete action in the middle of its
own list keeps it there, so the append adds nothing and overrides nothing.
Restoring the insert puts "Delete selected" first and fails the ordering
checks, naming the menu in the order an operator would have seen it.

Run: uv run hyper-test admin_delete_action_last
"""

import asyncio
import re

from hyperdjango import HyperApp
from hyperdjango.admin import ADMIN_SESSION_COOKIE, HyperAdmin
from hyperdjango.admin.fields import Action
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# env-boundary: the suite-local database locator every db_isolated file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ADMIN_SECRET = "admin-delete-last-secret-0123456789"
ADMIN_PASSWORD = "Quartz-Lantern-8261"
FORM_HEADERS = {"content-type": "application/x-www-form-urlencoded"}

WIDGET_SLUG = "widgets"
GADGET_SLUG = "gadgets"

# The order the rendered <option> list has to end in. A menu whose first entry
# is the irreversible one is the defect; these are what an operator sees.
WIDGET_EXPECTED = ["approve_widgets", "archive_widgets", "delete_selected"]
GADGET_EXPECTED = ["approve_gadgets", "delete_selected", "archive_gadgets"]

_OPTION = re.compile(r'<option value="([^"]+)"')


class Widget(TimestampMixin, Model):
    """A model whose application declares safe actions and no delete action."""

    class Meta:
        table = "admin_delete_last_widgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


class Gadget(TimestampMixin, Model):
    """A model that declares the delete action itself, deliberately not last."""

    class Meta:
        table = "admin_delete_last_gadgets"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


async def _noop_action(config, request, selected_ids) -> str:
    """A safe bulk action. What it does is beside the point; where it sits is not."""
    return f"Touched {len(selected_ids)}."


def build_admin() -> tuple[HyperApp, HyperAdmin]:
    app = HyperApp(title="admin-delete-last-fixture", debug=False)
    admin = HyperAdmin(app, prefix="/admin", secret_key=ADMIN_SECRET)
    admin.register(
        Widget,
        slug=WIDGET_SLUG,
        list_display=["id", "name"],
        actions=[
            Action("approve_widgets", "Approve selected", _noop_action),
            Action("archive_widgets", "Archive selected", _noop_action),
        ],
    )
    admin.register(
        Gadget,
        slug=GADGET_SLUG,
        list_display=["id", "name"],
        actions=[
            Action("approve_gadgets", "Approve selected", _noop_action),
            Action(
                name="delete_selected",
                label="Delete selected",
                handler=admin._builtin_delete_action,
                confirm=True,
            ),
            Action("archive_gadgets", "Archive selected", _noop_action),
        ],
    )
    return app, admin


def admin_login(client: TestClient, username: str) -> None:
    """Sign a client in, so the changelist renders rather than redirecting."""
    client.post(
        "/admin/login/",
        data=f"username={username}&password={ADMIN_PASSWORD}",
        headers=FORM_HEADERS,
    )
    check(
        "the administrator is signed in",
        client.cookie(ADMIN_SESSION_COOKIE) is not None,
        str(client.cookie(ADMIN_SESSION_COOKIE)),
    )


def menu_options(client: TestClient, slug: str) -> list[str]:
    """The bulk-action names the changelist actually offers, in page order."""
    html = client.get(f"/admin/{slug}/").text()
    known = set(WIDGET_EXPECTED) | set(GADGET_EXPECTED)
    return [name for name in _OPTION.findall(html) if name in known]


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await db.execute("DROP TABLE IF EXISTS admin_delete_last_widgets CASCADE")
        await db.execute("DROP TABLE IF EXISTS admin_delete_last_gadgets CASCADE")
        await create_table_for_model(Widget, db=db)
        await create_table_for_model(Gadget, db=db)
        await Widget.objects.create(name="first")
        await Gadget.objects.create(name="first")
        # Through the checker, so the privilege is the RBAC role the admin's
        # login gate reads and the columns are its projection.
        await PermissionChecker(db).create_user(
            "admin-delete-last",
            ADMIN_PASSWORD,
            email="admin-delete-last@example.test",
            is_staff=True,
            is_superuser=True,
        )

        app, admin = build_admin()

        print("\n── the built-in delete action is added last ──")
        widget_actions = [a.name for a in admin._models[WIDGET_SLUG].actions]
        check(
            "the model's own actions come first, in the order it declared them",
            widget_actions == WIDGET_EXPECTED,
            f"actions in order: {widget_actions}",
        )
        check(
            "and the destructive one is last, not first",
            widget_actions[-1] == "delete_selected",
            f"first entry is {widget_actions[0]!r}",
        )

        print("\n── which is the order the changelist offers ──")
        client = TestClient(app)
        admin_login(client, "admin-delete-last")
        rendered = menu_options(client, WIDGET_SLUG)
        check(
            "the rendered menu offers every action the model has",
            rendered == WIDGET_EXPECTED,
            f"menu in page order: {rendered}",
        )
        check(
            "an operator opening the menu sees a safe action first",
            rendered[0] != "delete_selected",
            f"menu in page order: {rendered}",
        )

        print("\n── a model that places delete itself keeps its own order ──")
        gadget_actions = [a.name for a in admin._models[GADGET_SLUG].actions]
        check(
            "nothing is appended to a model that declared the delete action",
            gadget_actions == GADGET_EXPECTED,
            f"actions in order: {gadget_actions}",
        )
        gadget_rendered = menu_options(client, GADGET_SLUG)
        check(
            "and its changelist renders that order unchanged",
            gadget_rendered == GADGET_EXPECTED,
            f"menu in page order: {gadget_rendered}",
        )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
