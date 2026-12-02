#!/usr/bin/env python3
"""A declared parent hierarchy can never hold a loop, and a loop never hangs a query.

What was wrong: RBAC groups, tenants and metering accounts each
name a parent row of their own table, and nothing in the database stopped a
loop. ``set_group_parent`` checked the ancestors and then wrote with no lock
held across the two, so two concurrent re-parents (A under B, B under A) each
saw no loop and both committed one; the admin Group form, ``import_policy``
and any raw ``UPDATE`` never ran a check at all. Every role-tree query was a
``WITH RECURSIVE ... UNION ALL`` with no stop, so for every member of a group
under the loop ``has_perm`` and login ran until the statement timeout, holding
a connection each time. The tenant walk had the same shape, and the metering
subtree walk, bounded only by depth, counted each account in a loop once per
trip around it — billing it up to 64 times.

Why it mattered: one admin edit or one race made login and every permission
check fail for everyone under the loop, and a loop in an account tree
over-billed.

What the fix is: ``Meta.acyclic_parent`` makes the TABLE hold the invariant —
a no-self-parent CHECK plus a BEFORE INSERT/UPDATE trigger that takes one
advisory lock per table (serialising every hierarchy writer, whoever sends the
write) and walks the new parent's chain, refusing a loop with
``HierarchyCycleError`` (SQLSTATE 23H01) and a chain past
``HIERARCHY_MAX_DEPTH`` with ``HierarchyDepthError`` (23H02). ``hyper setup``,
the migration diff and the RBAC self-repair all install it. Every recursive
walk over such a table stops at the first repeated row (``CYCLE``) and at the
depth bound.

This proves, over a real database: a self-parent, a 2-step and a 3-step loop
are refused by the table from a raw ``UPDATE`` and leave the row as it was; the
CHECK alone refuses a self-parent with the trigger disabled; two threads
re-parenting A→B and B→A concurrently — raw statements in overlapping
transactions, and ``set_group_parent`` — commit exactly one edge and the other
gets ``HierarchyCycleError``, after which ``has_perm`` answers; under
REPEATABLE READ a stale snapshot cannot commit the loop; a chain may be 32
rows and no more; a loop injected with the guard disabled leaves ``has_perm``,
the role tree, the explanation, the tenant chain and both metering walks
terminating with each row counted once, and the ancestor readers refusing it
by name; a policy import that reverses an existing edge is written; the
self-repair reinstalls a missing guard and drops a stale one; the migration
diff is empty for the guarded table; the refusal maps to HTTP 409.

# hyper-test: db_isolated
"""

import asyncio
import threading

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import Group, User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import (
    HIERARCHY_CYCLE_SQLSTATE,
    HIERARCHY_DEPTH_SQLSTATE,
    IntegrityError,
    TransactionRollback,
)
from hyperdjango.exceptions import exception_to_response
from hyperdjango.hierarchy import (
    HIERARCHY_MAX_DEPTH,
    AcyclicGuard,
    HierarchyCycleError,
    HierarchyDepthError,
    HierarchyError,
    drop_acyclic_guard_sql,
)
from hyperdjango.metering import _ANCESTOR_CTE, _SUBTREE_CTE, MeterAccount
from hyperdjango.migrations import (
    DatabaseIntrospector,
    ModelExtractor,
    SchemaDiffer,
    SchemaRepairer,
)
from hyperdjango.models import acyclic_guard, create_table_for_model
from hyperdjango.tenancy import (
    Tenant,
    TenantHierarchyError,
    ensure_tenant_table,
    get_tenant_hierarchy,
)
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
PERM = "widget.view_widget"
GROUP_GUARD = acyclic_guard(Group)


async def raw_parent(db: Database, table: str, child: int, parent: int | None) -> None:
    await db.execute(f"UPDATE {table} SET parent_id = $1 WHERE id = $2", parent, child)


async def refusal(awaitable) -> BaseException | None:
    """The exception ``awaitable`` raised, or None."""
    try:
        await awaitable
    # blind-except: the raised exception is the outcome under test, returned to
    # the caller and asserted there
    except BaseException as exc:
        return exc
    return None


async def parent_of(db: Database, group_id: int) -> int | None:
    return await db.query_val(
        "SELECT parent_id FROM hyper_groups WHERE id = $1", group_id
    )


async def with_guard_disabled(db: Database, table: str, name: str, statements):
    """Run raw writes the way a database from before the guard holds them."""
    await db.execute(f"ALTER TABLE {table} DISABLE TRIGGER {name}")
    for sql, *params in statements:
        await db.execute(sql, *params)
    await db.execute(f"ALTER TABLE {table} ENABLE TRIGGER {name}")


# ── the table refuses a loop from a raw writer ────────────────────────────


async def test_direct_and_multi_step(db: Database, checker: PermissionChecker) -> None:
    a = await checker.create_group("loop-a")
    b = await checker.create_group("loop-b", parent_id=a.id)
    c = await checker.create_group("loop-c", parent_id=b.id)

    exc = await refusal(raw_parent(db, "hyper_groups", a.id, a.id))
    check(
        "a raw self-parent is refused as a cycle",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    check(
        "the refusal carries the cycle SQLSTATE and the invariant's name",
        isinstance(exc, HierarchyCycleError)
        and exc.sqlstate == HIERARCHY_CYCLE_SQLSTATE
        and exc.constraint_name == GROUP_GUARD.check.name,
        repr(exc),
    )
    check(
        "the named error is an IntegrityError",
        isinstance(exc, IntegrityError),
    )

    exc = await refusal(raw_parent(db, "hyper_groups", a.id, b.id))
    check(
        "a 2-step loop (A under its child B) is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    exc = await refusal(raw_parent(db, "hyper_groups", a.id, c.id))
    check(
        "a 3-step loop (A under its grandchild C) is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    check("and A is still a root", await parent_of(db, a.id) is None)

    exc = await refusal(
        db.execute(
            "INSERT INTO hyper_groups (id, name, parent_id, priority, "
            "rate_limit_tier) VALUES (9000001, 'loop-self-insert', 9000001, 0, '')"
        )
    )
    check(
        "an INSERT naming itself as parent is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )

    exc = await refusal(
        db.execute(
            "UPDATE hyper_groups SET parent_id = CASE id WHEN $1 THEN $2 "
            "ELSE $1 END WHERE id IN ($1, $2)",
            b.id,
            c.id,
        )
    )
    check(
        "one statement swapping two parents into a loop is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )

    ok = await refusal(raw_parent(db, "hyper_groups", c.id, a.id))
    check("an acyclic re-parent is written", ok is None, repr(ok))
    check("to the value asked for", await parent_of(db, c.id) == a.id)
    await raw_parent(db, "hyper_groups", c.id, b.id)

    await db.execute(f"ALTER TABLE hyper_groups DISABLE TRIGGER {qi_name(GROUP_GUARD)}")
    exc = await refusal(raw_parent(db, "hyper_groups", a.id, a.id))
    await db.execute(f"ALTER TABLE hyper_groups ENABLE TRIGGER {qi_name(GROUP_GUARD)}")
    check(
        "with the trigger off, the CHECK still refuses a self-parent",
        isinstance(exc, IntegrityError)
        and exc.sqlstate == "23514"
        and exc.constraint_name == GROUP_GUARD.check.name,
        repr(exc),
    )


def qi_name(guard: AcyclicGuard) -> str:
    return f'"{guard.name}"'


# ── concurrent re-parents ─────────────────────────────────────────────────


def race_raw(db: Database, a_id: int, b_id: int) -> dict[str, BaseException | None]:
    """A→B in one open transaction; B→A from another thread while it is open."""
    first_holds = threading.Event()
    outcome: dict[str, BaseException | None] = {}

    def first() -> None:
        async def go() -> None:
            async with db.transaction():
                await raw_parent(db, "hyper_groups", a_id, b_id)
                first_holds.set()
                await asyncio.sleep(0.3)

        outcome["first"] = asyncio.run(refusal(go()))
        first_holds.set()

    def second() -> None:
        first_holds.wait()

        async def go() -> None:
            async with db.transaction():
                await raw_parent(db, "hyper_groups", b_id, a_id)

        outcome["second"] = asyncio.run(refusal(go()))

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcome


def race_checker(db: Database, a_id: int, b_id: int) -> list[BaseException | None]:
    """Two threads, released together: set_group_parent(A, B) and (B, A)."""
    barrier = threading.Barrier(2)
    outcomes: list[BaseException | None] = [None, None]

    def run(slot: int, child: int, parent: int) -> None:
        barrier.wait()
        outcomes[slot] = asyncio.run(
            refusal(PermissionChecker(db).set_group_parent(child, parent))
        )

    threads = [
        threading.Thread(target=run, args=(0, a_id, b_id)),
        threading.Thread(target=run, args=(1, b_id, a_id)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return outcomes


async def edges(db: Database, *ids: int) -> dict[int, int | None]:
    rows = await db.query(
        "SELECT id, parent_id FROM hyper_groups WHERE id = ANY($1::bigint[])",
        list(ids),
    )
    return {row["id"]: row["parent_id"] for row in rows}


def test_concurrent(db: Database) -> None:
    async def make() -> tuple[int, int, User]:
        checker = PermissionChecker(db)
        a = await checker.create_group("race-a")
        b = await checker.create_group("race-b")
        await checker.grant_group_perm(b.id, "view_widget", "widget")
        member = await checker.create_user("race-member", "race-password-123456")
        await checker.add_user_to_group(member.id, a.id)
        return a.id, b.id, member

    a_id, b_id, member = asyncio.run(make())
    outcome = race_raw(db, a_id, b_id)
    check(
        "raw race: the first transaction commits A under B",
        outcome.get("first") is None,
        repr(outcome),
    )
    check(
        "raw race: the second, B under A, is refused with the named error",
        isinstance(outcome.get("second"), HierarchyCycleError),
        repr(outcome),
    )
    stored = asyncio.run(edges(db, a_id, b_id))
    check(
        "raw race: exactly one edge committed",
        stored == {a_id: b_id, b_id: None},
        repr(stored),
    )

    async def perm() -> bool:
        return await PermissionChecker(db).has_perm(member, PERM)

    check(
        "has_perm for a member answers after the race (inherits through A→B)",
        asyncio.run(perm()) is True,
    )

    async def reset_and_make() -> tuple[int, int]:
        await raw_parent(db, "hyper_groups", a_id, None)
        checker = PermissionChecker(db)
        c = await checker.create_group("race-c")
        d = await checker.create_group("race-d")
        return c.id, d.id

    c_id, d_id = asyncio.run(reset_and_make())
    outcomes = race_checker(db, c_id, d_id)
    committed = [o for o in outcomes if o is None]
    refused = [o for o in outcomes if isinstance(o, HierarchyCycleError)]
    check(
        "set_group_parent race: exactly one commits, the other is refused by name",
        len(committed) == 1 and len(refused) == 1,
        repr(outcomes),
    )
    stored = asyncio.run(edges(db, c_id, d_id))
    check(
        "set_group_parent race: the committed hierarchy is one edge",
        sorted(v is None for v in stored.values()) == [False, True],
        repr(stored),
    )


def test_repeatable_read(db: Database) -> None:
    """A snapshot older than a committed edge cannot commit the loop it closes."""

    async def make() -> tuple[int, int]:
        checker = PermissionChecker(db)
        a = await checker.create_group("rr-a")
        b = await checker.create_group("rr-b")
        return a.id, b.id

    a_id, b_id = asyncio.run(make())
    snapshot_taken = threading.Event()
    edge_committed = threading.Event()
    outcome: dict[str, BaseException | None] = {}

    def stale_writer() -> None:
        async def go() -> None:
            async with db.transaction(isolation_level="repeatable_read"):
                await db.query_val("SELECT count(*) FROM hyper_groups")
                snapshot_taken.set()
                edge_committed.wait()
                await raw_parent(db, "hyper_groups", b_id, a_id)

        outcome["stale"] = asyncio.run(refusal(go()))
        snapshot_taken.set()

    thread = threading.Thread(target=stale_writer)
    thread.start()
    snapshot_taken.wait()

    async def commit_edge() -> None:
        await raw_parent(db, "hyper_groups", a_id, b_id)

    outcome["fresh"] = asyncio.run(refusal(commit_edge()))
    edge_committed.set()
    thread.join()
    stale = outcome.get("stale")
    check(
        "repeatable read: the edge committed after the snapshot stands",
        outcome.get("fresh") is None,
        repr(outcome),
    )
    check(
        "repeatable read: the stale transaction's closing edge is refused",
        isinstance(stale, (TransactionRollback, HierarchyError)),
        repr(stale),
    )
    stored = asyncio.run(edges(db, a_id, b_id))
    check(
        "repeatable read: no loop committed",
        stored == {a_id: b_id, b_id: None},
        repr(stored),
    )


# ── the depth bound ───────────────────────────────────────────────────────


async def test_depth(db: Database, checker: PermissionChecker) -> None:
    chain = [await checker.create_group("deep-0")]
    await checker.grant_group_perm(chain[0].id, "view_widget", "widget")
    for level in range(1, HIERARCHY_MAX_DEPTH):
        chain.append(
            await checker.create_group(f"deep-{level}", parent_id=chain[-1].id)
        )
    check(
        f"a chain of {HIERARCHY_MAX_DEPTH} groups is written",
        len(await checker.get_role_ancestors(chain[-1].id)) == HIERARCHY_MAX_DEPTH,
    )
    exc = await refusal(checker.create_group("deep-over", parent_id=chain[-1].id))
    check(
        "one more level is refused with the depth error",
        isinstance(exc, HierarchyDepthError)
        and exc.sqlstate == HIERARCHY_DEPTH_SQLSTATE,
        repr(exc),
    )
    member = await checker.create_user("deep-member", "deep-password-123456")
    await checker.add_user_to_group(member.id, chain[-1].id)
    check(
        "a member at the bottom of a full-depth chain inherits from its root",
        await PermissionChecker(db).has_perm(member, PERM) is True,
    )

    # Past the bound, as only a guard-less writer can make it.
    extra = []
    for level in range(3):
        extra.append(await checker.create_group(f"deep-extra-{level}"))
    parents = [chain[-1].id, extra[0].id, extra[1].id]
    await with_guard_disabled(
        db,
        "hyper_groups",
        qi_name(GROUP_GUARD),
        [
            ("UPDATE hyper_groups SET parent_id = $1 WHERE id = $2", parent, e.id)
            for parent, e in zip(parents, extra, strict=True)
        ],
    )
    exc = await refusal(checker.get_role_ancestors(extra[-1].id))
    check(
        "an over-deep chain read by get_role_ancestors is refused by name",
        isinstance(exc, HierarchyDepthError),
        repr(exc),
    )
    deep = await checker.create_user("too-deep-member", "deep-password-123456")
    await checker.add_user_to_group(deep.id, extra[-1].id)
    tree = await PermissionChecker(db)._get_role_tree_by_id(deep.id)
    check(
        "the role tree of a member under it stops at the bound",
        len(tree) == HIERARCHY_MAX_DEPTH,
        str(len(tree)),
    )
    check(
        "and has_perm answers (the root lies past the bound)",
        await PermissionChecker(db).has_perm(deep, PERM) is False,
    )


# ── a loop that got in anyway ─────────────────────────────────────────────


async def test_injected_cycle(db: Database, checker: PermissionChecker) -> None:
    a = await checker.create_group("inject-a")
    b = await checker.create_group("inject-b")
    await checker.grant_group_perm(b.id, "view_widget", "widget")
    member = await checker.create_user("inject-member", "inject-password-123456")
    await checker.add_user_to_group(member.id, a.id)
    await with_guard_disabled(
        db,
        "hyper_groups",
        qi_name(GROUP_GUARD),
        [
            ("UPDATE hyper_groups SET parent_id = $1 WHERE id = $2", b.id, a.id),
            ("UPDATE hyper_groups SET parent_id = $1 WHERE id = $2", a.id, b.id),
        ],
    )
    check(
        "the loop is in the table",
        await edges(db, a.id, b.id) == {a.id: b.id, b.id: a.id},
    )
    fresh = PermissionChecker(db)
    check(
        "has_perm for a member of the loop terminates with the loop's grants",
        await fresh.has_perm(member, PERM) is True,
    )
    tree = await fresh._get_role_tree_by_id(member.id)
    check(
        "the role tree terminates and holds each group of the loop",
        set(tree) == {a.id, b.id},
        repr(tree),
    )
    authz = await fresh.roles_and_scoped_permissions(
        member.id, permissions_in=TenantKey.plain(1)
    )
    check(
        "the login read terminates with the loop's grants",
        PERM in authz.permissions,
        repr(authz),
    )
    exc = await refusal(fresh.get_role_ancestors(a.id))
    check(
        "get_role_ancestors reports the loop by name",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    explained = await fresh.explain_effective_permissions(member.id)
    inherited = [
        p for p in explained["inherited_permissions"] if p["codename"] == "view_widget"
    ]
    check(
        "the explanation terminates and names the grant once",
        len(inherited) == 1,
        repr(inherited),
    )
    exc = await refusal(checker.set_group_parent(a.id, None))
    check("the loop can be broken through the checker", exc is None, repr(exc))


async def test_tenants(db: Database) -> None:
    await ensure_tenant_table(db)
    root = Tenant(name="Acyclic Root", slug="acyclic-root")
    await root.save()
    child = Tenant(name="Acyclic Child", slug="acyclic-child", parent_id=root.id)
    await child.save()
    exc = await refusal(raw_parent(db, "hyper_tenants", root.id, child.id))
    check(
        "a raw tenant write closing a loop is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    guard = acyclic_guard(Tenant)
    await with_guard_disabled(
        db,
        "hyper_tenants",
        f'"{guard.name}"',
        [("UPDATE hyper_tenants SET parent_id = $1 WHERE id = $2", child.id, root.id)],
    )
    exc = await refusal(get_tenant_hierarchy(db, child.id))
    check(
        "the tenant chain over an injected loop ends in a refusal",
        isinstance(exc, TenantHierarchyError),
        repr(exc),
    )
    await raw_parent(db, "hyper_tenants", root.id, None)


async def test_meter_accounts(db: Database) -> None:
    await create_table_for_model(MeterAccount, db=db, drop=True)
    for account, parent in (("org", None), ("team", "org"), ("user", "team")):
        await MeterAccount(account_id=account, parent_account_id=parent).save()

    async def reparent(account: str, parent: str | None) -> None:
        await db.execute(
            "UPDATE hyper_meter_accounts SET parent_account_id = $1 "
            "WHERE account_id = $2",
            parent,
            account,
        )

    exc = await refusal(reparent("org", "org"))
    check(
        "an account naming itself as parent is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    exc = await refusal(reparent("org", "user"))
    check(
        "an account loop through its key column is refused",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )
    guard = acyclic_guard(MeterAccount)
    await db.execute(f'ALTER TABLE hyper_meter_accounts DISABLE TRIGGER "{guard.name}"')
    await reparent("org", "user")
    await db.execute(f'ALTER TABLE hyper_meter_accounts ENABLE TRIGGER "{guard.name}"')

    rows = await db.query(
        _SUBTREE_CTE + "SELECT account_id FROM subtree WHERE NOT is_cycle",
        ["org"],
    )
    ids = [row["account_id"] for row in rows]
    check(
        "the subtree walk over an injected loop counts each account once",
        sorted(ids) == ["org", "team", "user"],
        repr(ids),
    )
    rows = await db.query(
        _ANCESTOR_CTE + "SELECT account_id FROM chain WHERE NOT is_cycle",
        "user",
    )
    ids = [row["account_id"] for row in rows]
    check(
        "the quota ancestor walk over it names each account once",
        sorted(ids) == ["org", "team", "user"],
        repr(ids),
    )
    await reparent("org", None)


# ── writers that re-parent in bulk ────────────────────────────────────────


async def test_policy_import_reverses_an_edge(checker: PermissionChecker) -> None:
    top = await checker.create_group("import-top")
    await checker.create_group("import-bottom", parent_id=top.id)

    def group(name: str, parent: str | None) -> dict[str, object]:
        return {
            "name": name,
            "tenant_kind": None,
            "tenant_id": None,
            "parent": None
            if parent is None
            else {"name": parent, "tenant_kind": None, "tenant_id": None},
            "priority": 0,
            "rate_limit_tier": "",
            "org_rank": None,
        }

    document = {
        "version": 3,
        "groups": [group("import-top", "import-bottom"), group("import-bottom", None)],
        "permissions": [],
        "user_groups": [],
        "group_permissions": [],
        "user_permissions": [],
        "object_permissions": [],
        "permission_rules": [],
        "field_permissions": [],
    }
    result = await checker.import_policy(document)
    check(
        "an import reversing an existing edge is written",
        result["errors"] == [],
        repr(result),
    )
    by_name = {
        row["name"]: row["parent_name"]
        for row in await checker.db.query(
            "SELECT g.name, p.name AS parent_name FROM hyper_groups g "
            "LEFT JOIN hyper_groups p ON p.id = g.parent_id "
            "WHERE g.name LIKE 'import-%'"
        )
    }
    check(
        "with the document's hierarchy",
        by_name == {"import-top": "import-bottom", "import-bottom": None},
        repr(by_name),
    )


# ── schema: setup, diff, repair ───────────────────────────────────────────


async def test_schema(db: Database) -> None:
    check(
        "every shipped hierarchy model declares its guard",
        all(
            acyclic_guard(model) is not None for model in (Group, Tenant, MeterAccount)
        ),
    )
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"hyper_groups"})
    )
    check(
        "the introspected table carries the guard trigger",
        GROUP_GUARD.name in snapshot.tables["hyper_groups"].triggers,
        repr(snapshot.tables["hyper_groups"].triggers),
    )
    ops = SchemaDiffer.diff([ModelExtractor.extract(Group)], snapshot)
    check(
        "the migration diff of the guarded table is empty",
        ops == [],
        repr([op.description() for op in ops]),
    )

    await db.execute(drop_acyclic_guard_sql("hyper_groups", GROUP_GUARD.name))
    await db.execute(
        f'ALTER TABLE hyper_groups DROP CONSTRAINT "{GROUP_GUARD.check.name}"'
    )
    stale = AcyclicGuard(
        table="hyper_groups",
        parent="parent_id",
        key="id",
        key_type="BIGINT",
        check=GROUP_GUARD.check,
    )
    await db.execute(stale.create_sql())
    plan = await SchemaRepairer.plan(db, Group)
    check(
        "the repair plan names the missing guard and check",
        plan.guard_names == (GROUP_GUARD.name,)
        and GROUP_GUARD.check.name in plan.check_names,
        repr(plan),
    )
    check(
        "and the stale guard",
        [op.name for op in plan.drop_stale_guards] == [stale.name],
        repr(plan.drop_stale_guards),
    )
    await ensure_rbac_tables(db)
    snapshot = await DatabaseIntrospector.introspect(
        db, only_tables=frozenset({"hyper_groups"})
    )
    check(
        "ensure_rbac_tables leaves exactly the declared guard",
        snapshot.tables["hyper_groups"].triggers == [GROUP_GUARD.name],
        repr(snapshot.tables["hyper_groups"].triggers),
    )
    plan = await SchemaRepairer.plan(db, Group)
    check("and no drift", not plan.has_drift, repr(plan))
    lone = await PermissionChecker(db).create_group("repaired-lone")
    exc = await refusal(raw_parent(db, "hyper_groups", lone.id, lone.id))
    check(
        "the repaired table refuses a loop again",
        isinstance(exc, HierarchyCycleError),
        repr(exc),
    )


def test_http_status() -> None:
    response = exception_to_response(
        HierarchyCycleError("loop", sqlstate=HIERARCHY_CYCLE_SQLSTATE)
    )
    check("a hierarchy refusal is a 409", response.status == 409, repr(response.status))


async def run_tests(db: Database) -> None:
    await drop_rbac_tables(db)
    await ensure_rbac_tables(db)
    checker = PermissionChecker(db)
    await checker.create_default_permissions("widget", "Widget")

    print("\n── the table refuses a loop ──")
    await test_direct_and_multi_step(db, checker)
    print("\n── the depth bound ──")
    await test_depth(db, checker)
    print("\n── a loop that got in anyway ──")
    await test_injected_cycle(db, checker)
    print("\n── tenants and metering accounts ──")
    await test_tenants(db)
    await test_meter_accounts(db)
    print("\n── policy import ──")
    await test_policy_import_reverses_an_edge(checker)
    print("\n── schema ──")
    await test_schema(db)
    test_http_status()


async def teardown(db: Database) -> None:
    await db.execute("DROP TABLE IF EXISTS hyper_meter_accounts CASCADE")
    await db.execute("DROP TABLE IF EXISTS hyper_tenants CASCADE")
    await drop_rbac_tables(db)
    await db.disconnect()


def main() -> bool:
    db = Database(DB_URL, max_size=8)
    asyncio.run(db.connect())
    set_db(db)
    asyncio.run(run_tests(db))
    print("\n── concurrent re-parents ──")
    test_concurrent(db)
    test_repeatable_read(db)
    asyncio.run(teardown(db))
    return finish()


if __name__ == "__main__":
    run_main(main)
