"""Provisioning grants that are already held changes nothing.

# hyper-test: db_isolated

Run: uv run hyper-test ensure_group_perms

What was wrong
--------------
``ensure_org_roles`` runs at every startup of an application that installs the
organization layer, and handed its whole role catalog to
``grant_group_perms``. That verb records a policy change: it raises the
generation every holder's session is checked against and writes one audit row
per grant asked for, an existing grant left alone by the INSERT. So every boot
of every organization service wrote one audit row per catalog grant (25 in the
default catalog) and re-materialised every role holder's session, with nothing
granted. The seed-idempotency gate found it as ``hyper_rbac_audit`` growing by
25 on every launch.

What this proves
----------------
``PermissionChecker.ensure_group_perms`` grants what is missing and returns it,
with one ``grant_perm`` audit row per grant made and a new policy generation;
asked again for the same grants (plus one naming a permission that does not
exist), it returns nothing, writes no audit row and leaves the generation where
it was. ``ensure_org_roles`` run twice writes its grants' audit rows once.

Peak RSS: about 150 MB — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import (
    GroupPermGrant,
    PermissionChecker,
    policy_generation,
)
from hyperdjango.auth.user import (
    GroupPermission,
    drop_rbac_tables,
    ensure_rbac_tables,
)
from hyperdjango.database import Database, set_db
from hyperdjango.orgs.models import ensure_org_tables
from hyperdjango.orgs.service import ensure_org_roles
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


async def _grant_rows(db: Database) -> int:
    return (
        await ActivityEvent.objects.using(db)
        .filter(verb="grant_perm", target_type="group")
        .count()
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        checker = PermissionChecker(db)
        await checker.create_default_permissions("widget", "Widget")
        group = await checker.create_group("widget_keepers")
        grants = [
            GroupPermGrant(group.id, "view_widget", "widget"),
            GroupPermGrant(group.id, "change_widget", "widget"),
        ]

        print("\n── the first ensure grants what is missing ──")
        before = policy_generation()
        made = await checker.ensure_group_perms(grants)
        check("both grants are made and returned", made == grants, repr(made))
        check("one grant_perm audit row per grant made", await _grant_rows(db) == 2)
        check("the policy generation moved", policy_generation() != before)
        held = await GroupPermission.objects.using(db).filter(group_id=group.id).count()
        check("the group holds both", held == 2, str(held))

        print("\n── asked again, nothing changes ──")
        settled = policy_generation()
        again = await checker.ensure_group_perms(
            [*grants, GroupPermGrant(group.id, "no_such_perm", "widget")]
        )
        check("nothing is granted", again == [], repr(again))
        check("no audit row is written", await _grant_rows(db) == 2)
        check("the policy generation stays", policy_generation() == settled)

        print("\n── ensure_org_roles twice audits its grants once ──")
        await ensure_org_tables(db)
        await ensure_org_roles(db)
        after_first = await _grant_rows(db)
        await ensure_org_roles(db)
        check(
            "the second run writes no grant_perm row",
            after_first > 2 and await _grant_rows(db) == after_first,
            f"{after_first} → {await _grant_rows(db)}",
        )
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
