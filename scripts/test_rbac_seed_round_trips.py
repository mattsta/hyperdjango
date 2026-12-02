"""Seeding RBAC costs round trips per verb call, not per row, and writes the same audit trail.

# hyper-test: db_isolated

Run: uv run hyper-test rbac_seed_round_trips

What was wrong
--------------
Counted with ``scripts/measure_setup_roundtrips.py``, a hyperticket
``hyper setup --drop --seed`` made 1 946 round trips (task-queue polls, which
follow wall time, left out), 209 of them reads of ``hyper_groups``, 110 of
``hyper_permissions``, 116 audit INSERTs, 69 generation bumps and 105
BEGIN/COMMIT pairs — on a busy host each round trip waits for the client and
the server to be scheduled in turn, so the count set the wall time. The verbs
did their work one row at a time:

* ``ensure_org_roles`` (run by every app start AND by the seed) read and
  created each catalog permission separately, ensured each role group by its
  own read, and granted each (role, permission) pair through
  ``grant_group_perm`` — a transaction of its own per pair that read the
  permission, read the group, raised the POLICY GENERATION, read the existing
  grant, inserted it, wrote an audit row and read the group again for the
  audit row's tenant. Some fifty pairs made fifty generation bumps, fifty
  BEGIN/COMMIT pairs and ~450 statements, twice.
* ``create_user(is_staff=..., is_superuser=...)`` granted each role through
  ``set_global_role`` — a group read, a group re-read inside
  ``add_user_to_group``, an existing-membership read, the insert, an audit
  row, a session invalidation and a column UPDATE per role — and
  ``ensure_admin_user`` then ensured and added both groups a second time,
  re-reading what ``create_user`` had just written.
* An organization membership (``OrgService._grant_roles``) resolved and
  granted each role on its own: a group read, an existing-grant read, an
  insert and an audit row per role; the rank check before it resolved the
  same roles again, one read each.

What changed
------------
The verbs are set-based: ``ensure_permissions``/``ensure_groups`` (one read,
and one INSERT of what is missing), ``grant_group_perms`` (one transaction,
one policy announcement, one INSERT of the grants, one INSERT of the audit
rows), ``grant_roles`` and ``set_global_roles`` (one INSERT or DELETE of the
memberships, one of the audit rows, one announcement), and the organization
service resolves a membership's roles with one read and hands them to the
grant. The one-row forms delegate to them, so there is one path. The same
hyperticket setup now makes 1 243 round trips: 24 group reads, 8 permission
reads, 34 audit INSERTs, 3 generation bumps, 40 BEGIN/COMMIT pairs.

What this proves
----------------
* A fixed RBAC shape — the organization role catalog ensured twice, an admin,
  three users two of them staff, a model's default permissions, a group
  granted four of them (and one that does not exist), a membership, a
  revocation and two organization-scoped role grants — costs round trips
  bounded by a formula in the verb calls, never in the rows: ensuring the
  catalog costs the same whether it holds one grant or fifty; a set of grants
  costs what one grant costs.
* The policy generation is raised once by the catalog run that grants, not
  once per grant, and not at all by a run that finds the catalog in place
  (``ensure_group_perms``): an application start re-ensuring its roles writes
  nothing, announces nothing and audits nothing.
* The audit table holds exactly the rows the one-row-at-a-time verbs wrote
  (the recorded set below), with two deliberate exceptions named there: the
  re-recorded memberships of ``ensure_admin_user``, and the catalog's grants
  re-recorded by every later run — a grant asked for while held is no change.
* ``OrgService.add_member`` with three roles costs exactly what it costs with
  one, and still records a ``grant_role`` row per role.

Peak RSS: 162 MB measured — one small pool and the RBAC and organization tables.
"""

from __future__ import annotations

import asyncio

from hyperdjango.audit import ActivityEvent
from hyperdjango.auth.permissions import (
    GroupPermGrant,
    PermissionChecker,
    read_policy_generation,
)
from hyperdjango.auth.user import Group, User, ensure_rbac_tables
from hyperdjango.auth.validators import PasswordSubject, random_password
from hyperdjango.database import Database, set_db
from hyperdjango.metering import MeterEngine
from hyperdjango.orgs.models import ensure_org_tables
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.roles import org_roles
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.wirecalls import WireLog, watch_wire_calls

DB_URL = isolated_database_url()

ORG_POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)

#: One normalized audit row: action, target type, target (a group or user
#: NAME in place of its id), the detail's items (group ids as names), and the
#: tenant as (kind, id) -- None for a site-wide change.
AuditRow = tuple[
    str,
    str,
    str,
    tuple[tuple[str, str | int | bool | None], ...],
    tuple[str, int] | None,
]

#: One ``grant_perm`` row per (role, permission) pair of the built-in catalog.
_CATALOG_GRANTS: list[AuditRow] = [
    ("grant_perm", "group", role, (("codename", codename), ("model", model)), None)
    for role, codename, model in (
        ("org:admin", "add", "membership"),
        ("org:admin", "audit", "organization"),
        ("org:admin", "change", "organization"),
        ("org:admin", "change_roles", "membership"),
        ("org:admin", "create", "apikey"),
        ("org:admin", "manage", "apikey"),
        ("org:admin", "remove", "membership"),
        ("org:admin", "view", "organization"),
        ("org:billing", "change", "subscription"),
        ("org:billing", "view", "subscription"),
        ("org:billing", "view", "organization"),
        ("org:member", "create", "apikey"),
        ("org:member", "view", "organization"),
        ("org:owner", "add", "membership"),
        ("org:owner", "audit", "organization"),
        ("org:owner", "change", "organization"),
        ("org:owner", "change", "subscription"),
        ("org:owner", "view", "subscription"),
        ("org:owner", "change_roles", "membership"),
        ("org:owner", "create", "apikey"),
        ("org:owner", "create", "organization"),
        ("org:owner", "delete", "organization"),
        ("org:owner", "manage", "apikey"),
        ("org:owner", "remove", "membership"),
        ("org:owner", "view", "organization"),
    )
]


def _password(name: str) -> str:
    """A password create_user accepts for the account ``name`` (a bare random
    token now and then contains a three-letter username and is refused)."""
    return random_password(PasswordSubject(username=name, email=f"{name}@example.test"))


def _created(name: str, rank: int | None) -> AuditRow:
    detail = (
        ("name", name),
        ("org_rank", rank),
        ("parent_id", None),
        ("priority", 100),
        ("tenant_id", None),
        ("tenant_kind", None),
    )
    return ("create_group", "group", name, detail, None)


#: The rows the one-row-at-a-time verbs wrote for the shape in
#: :func:`_scenario`, recorded from them — minus the two ``add_to_group`` rows
#: ``ensure_admin_user`` wrote AFTER ``create_user`` had already granted
#: staff and superuser (and recorded it): those re-recorded a membership the
#: same call had just written, the re-read this change removes.
EXPECTED: list[AuditRow] = [
    # ensure_org_roles, twice: the groups and their grants once — the second
    # run finds everything in place and records nothing.
    _created("org:admin", 50),
    _created("org:billing", 20),
    _created("org:member", 10),
    _created("org:owner", 100),
    *_CATALOG_GRANTS,
    # ensure_admin_user, then the staff users.
    _created("staff", None),
    _created("superuser", None),
    ("add_to_group", "user", "admin", (("group_id", "staff"),), None),
    ("add_to_group", "user", "admin", (("group_id", "superuser"),), None),
    ("add_to_group", "user", "ann", (("group_id", "staff"),), None),
    ("add_to_group", "user", "ben", (("group_id", "staff"),), None),
    # the editors group, four real grants (the fifth names no permission),
    # a membership and a revocation.
    _created("editors", None),
    *[
        (
            "grant_perm",
            "group",
            "editors",
            (("codename", f"{action}_widget"), ("model", "widget")),
            None,
        )
        for action in ("add", "change", "delete", "view")
    ],
    ("add_to_group", "user", "ann", (("group_id", "editors"),), None),
    ("remove_from_group", "user", "ben", (("group_id", "staff"),), None),
    # two organization-scoped role grants.
    # Recorded with the scope's kind as well as its id, in the detail and
    # on the row: plain tenant 7, not organization 7.
    (
        "grant_role",
        "user",
        "cat",
        (("group_id", "org:admin"), ("tenant_id", 7), ("tenant_kind", "tenant")),
        ("tenant", 7),
    ),
    (
        "grant_role",
        "user",
        "cat",
        (("group_id", "org:member"), ("tenant_id", 7), ("tenant_kind", "tenant")),
        ("tenant", 7),
    ),
]

# Round-trip ceilings, each a formula in verb calls. ``ensure_org_roles``:
# permissions read (+ one INSERT when some are new), groups read (+ one INSERT
# and one audit INSERT when some are new), the grants already held read, then —
# only when some are missing — ONE grant transaction: BEGIN, groups read,
# policy bump, grants INSERT, audit INSERT, COMMIT. All in place, there is no
# transaction at all.
CATALOG_COLD = 2 + 3 + 1 + 6
CATALOG_WARM = 1 + 1 + 1
# create_user(is_staff=True): user INSERT, then set_global_roles — groups read,
# BEGIN, memberships INSERT, audit INSERT, column UPDATE, COMMIT.
STAFF_USER = 1 + 6
# ensure_admin_user: the username read, then create_user with both roles — on
# a database where neither group exists yet, so ensuring them also costs their
# one INSERT and their one audit INSERT.
ADMIN_USER = 1 + STAFF_USER + 2


async def _normalized_audit(db: Database) -> list[AuditRow]:
    groups = {g.id: g.name for g in await Group.objects.using(db).all()}
    users = {u.id: u.username for u in await User.objects.using(db).all()}
    rows: list[AuditRow] = []
    for entry in await ActivityEvent.objects.using(db).order_by("id").all():
        target = entry.target_id
        if entry.target_type == "group" and target:
            target = groups[int(target)]
        elif entry.target_type == "user":
            target = users[int(target)]
        detail = dict(entry.detail)
        group_id = detail.get("group_id")
        if isinstance(group_id, int):
            detail["group_id"] = groups[group_id]
        rows.append(
            (
                entry.verb,
                entry.target_type,
                target,
                tuple(sorted(detail.items())),
                None
                if entry.tenant_id is None
                else (entry.tenant_kind.value, entry.tenant_id),
            )
        )
    return sorted(rows, key=repr)


async def _counted(log: WireLog, label: str, ceiling: int, call) -> None:
    log.clear()
    with watch_wire_calls(log):
        await call
    check(
        f"{label} costs at most {ceiling} round trips",
        log.count <= ceiling,
        f"{log.count}: " + " | ".join(c.sql[:60] for c in log.calls),
    )


async def _scenario(db: Database) -> None:
    checker = PermissionChecker(db)
    log = WireLog()
    catalog_grants = sum(len(role.permissions) for role in org_roles())
    before = await read_policy_generation(db)
    await _counted(
        log,
        f"ensuring the role catalog ({catalog_grants} grants) the first time",
        CATALOG_COLD,
        ensure_org_roles(db),
    )
    await _counted(
        log, "ensuring it again, all in place", CATALOG_WARM, ensure_org_roles(db)
    )
    check(
        "the policy generation is raised once by the run that granted, and not "
        "by the run that found everything in place",
        await read_policy_generation(db) - before == 1,
        f"raised by {await read_policy_generation(db) - before}",
    )
    await _counted(
        log,
        "ensure_admin_user",
        ADMIN_USER,
        checker.ensure_admin_user(
            password=random_password(PasswordSubject(username="admin"))
        ),
    )
    users: dict[str, User] = {}
    for name, staff in (("ann", True), ("ben", True), ("cat", False)):
        log.clear()
        with watch_wire_calls(log):
            users[name] = await checker.create_user(
                name,
                _password(name),
                email=f"{name}@example.test",
                is_staff=staff,
            )
        ceiling = STAFF_USER if staff else 1
        check(
            f"create_user({name}, is_staff={staff}) costs at most {ceiling}",
            log.count <= ceiling,
            f"{log.count}",
        )
    await _counted(
        log,
        "four default permissions",
        2,
        checker.create_default_permissions("widget", "widget"),
    )
    editors = await checker.ensure_group("editors")
    # One grant, then the four remaining ones plus one naming no permission:
    # the set costs what the single grant does.
    log.clear()
    with watch_wire_calls(log):
        await checker.grant_group_perm(editors.id, "add_widget", "widget")
    one_grant = log.count
    log.clear()
    with watch_wire_calls(log):
        await checker.grant_group_perms(
            [
                GroupPermGrant(editors.id, f"{action}_widget", "widget")
                for action in ("change", "delete", "view", "nope")
            ]
        )
    check(
        "four grants cost what one grant costs",
        log.count == one_grant,
        f"one: {one_grant}, four: {log.count}",
    )
    await checker.add_user_to_group(users["ann"].id, editors.id)
    await checker.set_global_role(users["ben"].id, "staff", False)
    admin_role = await checker.get_group_by_name("org:admin")
    member_role = await checker.get_group_by_name("org:member")
    assert admin_role is not None and member_role is not None
    await _counted(
        log,
        "two organization-scoped role grants in one call",
        2,
        checker.grant_roles(
            users["cat"].id, [admin_role, member_role], tenant=TenantKey.plain(7)
        ),
    )


async def _memberships(db: Database) -> None:
    """A membership's roles are resolved and granted once, whatever their number."""
    await ensure_org_tables(db)
    await MeterEngine(db).ensure_tables()
    service = OrgService(db, ORG_POLICY)
    checker = PermissionChecker(db)
    owner = await checker.create_user(
        "owner", _password("owner"), email="owner@example.test"
    )
    org = await service.create_org(owner, "rsb-org", "RSB")
    log = WireLog()
    costs: dict[int, int] = {}
    for name, roles in (
        ("one", ("member",)),
        ("three", ("admin", "member", "billing")),
    ):
        member = await checker.create_user(
            name, _password(name), email=f"{name}@example.test"
        )
        log.clear()
        with watch_wire_calls(log):
            await service.add_member(owner, org, member, roles=roles)
        costs[len(roles)] = log.count
        granted = (
            await ActivityEvent.objects.using(db)
            .filter(verb="grant_role", target_id=str(member.id), tenant_id=org.id)
            .count()
        )
        check(
            f"adding a member with {len(roles)} role(s) records a grant_role row each",
            granted == len(roles),
            f"{granted}",
        )
    check(
        "adding a member with three roles costs what adding one with one role does",
        costs[3] == costs[1],
        f"{costs}",
    )


async def _main() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await ensure_rbac_tables(db=db)
        # The query cache asks the server what this handle reaches once, at
        # its first write: the handle's cost, not any verb's, so it is paid
        # before the counting starts.
        db.cache_source_now()
        await _scenario(db)
        audit = await _normalized_audit(db)
        missing = [row for row in EXPECTED if row not in audit]
        extra = [row for row in audit if row not in EXPECTED]
        check(
            "the audit trail holds exactly the recorded rows",
            audit == sorted(EXPECTED, key=repr),
            f"{len(audit)} rows, {len(EXPECTED)} expected; missing {missing[:5]}; "
            f"extra {extra[:5]}",
        )
        await _memberships(db)
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(_main())
    return finish()


if __name__ == "__main__":
    run_main(main)
