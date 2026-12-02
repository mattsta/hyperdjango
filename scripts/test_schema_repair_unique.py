"""Schema repair brings UNIQUE constraints to the model, and the roster's key is org-first.

# hyper-test: db_isolated

Run: uv run hyper-test schema_repair_unique

What was wrong
--------------
``SchemaRepairer`` never touched a UNIQUE constraint. A uniqueness a model
gained after its table was created (a field made ``unique=True``, a new
``unique_together``) never reached the table, so duplicates the model forbids
went on being written; a ``unique_together`` whose column ORDER changed kept
the old order (and the index access paths it gives); and one the model
withdrew stayed, refusing writes the model allows.

That last shape is the one the organization roster needed. ``hyper_memberships``
carried ``UNIQUE (user_id, org_id)`` beside the roster index ``(org_id,
user_id) INCLUDE (state)``: two two-column indexes over one pair. On a table
whose rows arrive interleaved across organizations, PostgreSQL 18 can prefer a
skip scan of the user-first unique for one organization's roster page over the
roster index — reading every other organization's members to find a page of
one. The robust shape is ONE unique index keyed organization-first, carrying
state (the roster, the seat count and the uniqueness all read it), plus a
plain ``(user_id)`` index for the other direction, which cannot be walked for
one organization's page and so never competes. Reaching that shape on an
existing database needs exactly what the repair lacked: rebuild the roster
index unique under its name, drop the withdrawn user-first constraint after it.

What this proves
----------------
A table from an older declaration — ``unique_together (a, b)``, a unique
``slug``, no unique on ``code``, and a hand-made constraint — is repaired to
``unique_together (b, a)`` (replaced in one transaction under the name a fresh
table gives it), ``code`` unique, the withdrawn ``slug`` constraint dropped,
and the hand-made one kept and reported. With two rows sharing a ``code``, the
repair refuses, naming the table, the constraint and the two rows, and adds
nothing. On ``hyper_memberships`` shaped as the previous release had it and
filled with 30 organizations' members interleaved on the heap around a late
organization's 2,000, the repair rebuilds ``idx_membership_org_state`` as the
unique ``(org_id, user_id) INCLUDE (state)``, adds ``idx_membership_user``
and drops the withdrawn ``(user_id, org_id)`` constraint, leaving exactly the
fresh shape; the late organization's roster page (measured with ``EXPLAIN
(ANALYZE, BUFFERS)``) is then read through the roster index within one heap
page per member plus the index descent — the page, never the table — and its
id-only form as an index-only scan of it, a user's memberships through
``idx_membership_user``, and a second
membership of the same user in the same organization is refused by the
rebuilt index and mapped to the service's "already a member" refusal. A fresh
``hyper_memberships`` has the same four indexes and no unique constraint.

Measured on an interleaved heap: roster page 53 -> 52 buffers, id page 4 -> 3,
both shapes through the roster index here — the flip removes the competing
user-first pair index rather than changing a plan this data reproduces.

Peak RSS: 149 MB (measured); the rows are generated inside PostgreSQL.
"""

from __future__ import annotations

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, ExplainResult, set_db
from hyperdjango.db.pgzig_connection import DatabaseError, IntegrityError
from hyperdjango.migrations import SchemaRepairer, SchemaRepairRefused
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.roster import ROSTER_ORDER
from hyperdjango.orgs.service import _integrity_refusal
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()
TABLE = "repair_unique_things"
MEMBERSHIPS = Membership._meta.table
EARLY_ORGS = 30
USERS = 30_000
LATE_MEMBERS = 2_000
PAGE = 50


class UniqueOld(TimestampMixin, Model):
    """The table as an older release of the model created it."""

    class Meta:
        table = TABLE
        unique_together = [("a", "b")]

    id: int = Field(primary_key=True, auto=True)
    a: int = Field(default=0)
    b: int = Field(default=0)
    slug: str = Field(default="", unique=True)
    code: str = Field(default="")


class UniqueNew(TimestampMixin, Model):
    """The model now: (b, a), a unique code, no unique slug."""

    class Meta:
        table = TABLE
        unique_together = [("b", "a")]

    id: int = Field(primary_key=True, auto=True)
    a: int = Field(default=0)
    b: int = Field(default=0)
    slug: str = Field(default="")
    code: str = Field(default="", unique=True)


async def _uniques(db: Database, table: str) -> dict[str, str]:
    rows = await db.query(
        "SELECT conname, pg_get_constraintdef(oid) AS def FROM pg_constraint "
        "WHERE conrelid = to_regclass($1) AND contype = 'u'",
        table,
    )
    return {str(r["conname"]): str(r["def"]) for r in rows}


async def _index_names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename = $1",
        table,
    )
    return {str(r["indexname"]) for r in rows}


async def _old_things(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    await create_table_for_model(UniqueOld, db=db)
    await db.execute(
        f"ALTER TABLE {TABLE} ADD CONSTRAINT operator_slug_code UNIQUE (slug, code)"
    )


async def _thing(db: Database, a: int, b: int, slug: str, code: str) -> None:
    await db.execute(
        f"INSERT INTO {TABLE} (a, b, slug, code, created_at, updated_at) "  # noqa: S608 — test-owned table
        "VALUES ($1, $2, $3, $4, now(), now())",
        a,
        b,
        slug,
        code,
    )


async def test_generic_uniques(db: Database) -> None:
    await _old_things(db)
    await _thing(db, 1, 2, "s1", "c1")
    await _thing(db, 2, 1, "s2", "c2")
    plan = await SchemaRepairer.plan(db, UniqueNew)
    check(
        "the plan replaces (a, b) with (b, a), adds code, drops slug, keeps the "
        "hand-made one",
        [(op.name, op.replaces) for op in plan.add_uniques]
        == [
            (f"{TABLE}_code_key", None),
            (f"{TABLE}_b_a_key", f"{TABLE}_a_b_key"),
        ]
        and [op.name for op in plan.drop_stale_uniques] == [f"{TABLE}_slug_key"]
        and plan.undeclared_uniques == ("operator_slug_code",),
        repr(plan.describe()),
    )
    await SchemaRepairer.repair(db, UniqueNew)
    found = await _uniques(db, TABLE)
    check(
        "the table carries (b, a), code and the hand-made constraint, nothing else",
        found
        == {
            f"{TABLE}_b_a_key": "UNIQUE (b, a)",
            f"{TABLE}_code_key": "UNIQUE (code)",
            "operator_slug_code": "UNIQUE (slug, code)",
        },
        repr(found),
    )
    refused = ""
    try:
        await _thing(db, 9, 9, "s1", "c3")
    except DatabaseError as exc:
        refused = str(exc)
    check("a repeated slug is accepted now", refused == "", refused)
    try:
        await _thing(db, 8, 8, "s4", "c1")
    except DatabaseError as exc:
        refused = str(exc)
    check("a repeated code is refused now", f"{TABLE}_code_key" in refused, refused)
    again = await SchemaRepairer.plan(db, UniqueNew)
    check("the repaired table plans no drift", not again.has_drift, repr(again))


async def test_duplicates_are_refused(db: Database) -> None:
    await _old_things(db)
    await _thing(db, 1, 2, "s1", "same")
    await _thing(db, 3, 4, "s2", "same")
    await _thing(db, 5, 6, "s3", "other")
    raised: SchemaRepairRefused | None = None
    try:
        await SchemaRepairer.repair(db, UniqueNew)
    except SchemaRepairRefused as exc:
        raised = exc
    refusal = raised.refusals[0] if raised is not None else None
    check(
        "the repair refuses, naming the table, the constraint and the two rows",
        refusal is not None
        and refusal.table == TABLE
        and refusal.subject == f"{TABLE}_code_key"
        and refusal.rows == 2,
        repr(raised),
    )
    check(
        "and adds no unique on code",
        f"{TABLE}_code_key" not in await _uniques(db, TABLE),
    )
    await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")


def _buffers(result: ExplainResult) -> int:
    plan = result.plan
    assert plan is not None
    return plan.shared_hit_blocks + plan.shared_read_blocks


def _indexes_used(result: ExplainResult) -> set[str]:
    return {node.index_name for node in result.index_scans if node.index_name}


async def _roster_page(db: Database, org_id: int) -> ExplainResult:
    """The roster's first page, as ``orgs.roster`` asks for it."""
    compiled = (
        Membership.objects.using(db)
        .filter(org_id=org_id)
        .order_by(*ROSTER_ORDER)
        .limit(PAGE)
        .to_sql()
    )
    return await db.explain(compiled.sql, *compiled.params, analyze=True, buffers=True)


async def _roster_ids(db: Database, org_id: int) -> ExplainResult:
    """The same page as the seat count and the id-only roster read it: the
    columns the roster index carries, so no heap page is needed."""
    compiled = (
        Membership.objects.using(db)
        .filter(org_id=org_id)
        .values("user_id", "state")
        .order_by(*ROSTER_ORDER)
        .limit(PAGE)
        .to_sql()
    )
    return await db.explain(compiled.sql, *compiled.params, analyze=True, buffers=True)


async def _user_memberships(db: Database, user_id: int) -> ExplainResult:
    """Which organizations one user belongs to."""
    compiled = Membership.objects.using(db).filter(user_id=user_id).to_sql()
    return await db.explain(compiled.sql, *compiled.params, analyze=True, buffers=True)


async def _populate_interleaved(db: Database) -> tuple[int, int]:
    """30 early organizations and a late one of 2,000, their memberships
    written in a scrambled order so every organization is spread over the
    whole heap. Returns the late organization's id and one of its users."""
    await db.execute(
        f"INSERT INTO {User._meta.table} (username, email, password_hash, "  # noqa: S608 — table name from the model
        "first_name, last_name, is_active, is_staff, is_superuser, "
        "created_at, updated_at) "
        "SELECT 'uq' || g, '', '', '', '', TRUE, FALSE, FALSE, now(), now() "
        "FROM generate_series(1, $1) AS g",
        USERS,
    )
    for n in range(EARLY_ORGS):
        # authority-write: fixture organizations; this file tests the schema repair at scale
        await Organization.objects.using(db).create(slug=f"uq-early-{n}", name="E")
    # authority-write: a fixture organization; this file tests the schema repair at scale
    late = await Organization.objects.using(db).create(slug="uq-late", name="Late")
    first_org = await db.query_val(
        f"SELECT min(id) FROM {Organization._meta.table}"  # noqa: S608 — table name from the model
    )
    early_users = USERS - LATE_MEMBERS
    per_org = early_users // EARLY_ORGS
    # authority-write: the heap shape is the measurement; no authority call
    # writes 30,000 memberships in a chosen physical order
    await db.execute(
        f"INSERT INTO {MEMBERSHIPS} (user_id, org_id, state, is_default, "  # noqa: S608 — table name from the model
        "created_at, updated_at) "
        "SELECT u.id, CASE WHEN u.rn > $1 THEN $2 "
        "  ELSE $3 + LEAST((u.rn - 1) / $4, $5 - 1) END, "
        "  'active', FALSE, now(), now() "
        f"FROM (SELECT id, row_number() OVER (ORDER BY id) AS rn "
        f"      FROM {User._meta.table} WHERE username LIKE 'uq%') AS u "
        "ORDER BY md5(u.id::text)",
        early_users,
        late.id,
        first_org,
        per_org,
        EARLY_ORGS,
    )
    late_user = await db.query_val(
        f"SELECT min(user_id) FROM {MEMBERSHIPS} WHERE org_id = $1",  # noqa: S608 — table name from the model
        late.id,
    )
    return late.id, int(late_user)


async def _shape_memberships_the_old_way(db: Database) -> None:
    """The unique and index set the previous release created."""
    await db.execute("DROP INDEX idx_membership_org_state")
    await db.execute("DROP INDEX idx_membership_user")
    await db.execute(
        f"CREATE INDEX idx_membership_org_state ON {MEMBERSHIPS} "
        "(org_id, user_id) INCLUDE (state)"
    )
    await db.execute(
        f"ALTER TABLE {MEMBERSHIPS} ADD CONSTRAINT "
        f"{MEMBERSHIPS}_user_id_org_id_key UNIQUE (user_id, org_id)"
    )


async def test_roster_flip(db: Database) -> None:
    fresh = await _index_names(db, MEMBERSHIPS)
    expected = {
        f"{MEMBERSHIPS}_pkey",
        "idx_membership_default",
        "idx_membership_org_state",
        "idx_membership_user",
    }
    check(
        "a fresh hyper_memberships has the roster unique and the user index",
        fresh == expected and await _uniques(db, MEMBERSHIPS) == {},
        repr(sorted(fresh)),
    )
    await _shape_memberships_the_old_way(db)
    late_id, late_user = await _populate_interleaved(db)
    await db.execute(f"VACUUM ANALYZE {MEMBERSHIPS}")
    before = await _roster_page(db, late_id)
    before_ids = await _roster_ids(db, late_id)
    print(
        f"  old shape: roster page {_buffers(before)} buffers via "
        f"{sorted(_indexes_used(before))}; id page {_buffers(before_ids)} via "
        f"{sorted(_indexes_used(before_ids))}"
    )

    repair = await SchemaRepairer.repair(db, Membership)
    check(
        "the repair rebuilds the roster index unique, adds the user index and "
        "drops the withdrawn (user_id, org_id) constraint",
        repair.rebuilt_indexes == ("idx_membership_org_state",)
        and any("idx_membership_user" in d for d in repair.added_indexes)
        and repair.dropped_uniques == (f"{MEMBERSHIPS}_user_id_org_id_key",),
        repr(repair),
    )
    await db.execute(f"ANALYZE {MEMBERSHIPS}")
    names = await _index_names(db, MEMBERSHIPS)
    check(
        "memberships now carry exactly the fresh shape",
        names == expected and await _uniques(db, MEMBERSHIPS) == {},
        repr(sorted(names)),
    )
    after = await _roster_page(db, late_id)
    after_ids = await _roster_ids(db, late_id)
    print(
        f"  new shape: roster page {_buffers(after)} buffers via "
        f"{sorted(_indexes_used(after))}; id page {_buffers(after_ids)} via "
        f"{sorted(_indexes_used(after_ids))}"
    )
    check(
        "the roster page is read through the roster index",
        _indexes_used(after) == {"idx_membership_org_state"},
        after.text,
    )
    check(
        "it returns a full page",
        after.plan is not None and after.plan.actual_rows == PAGE,
        after.text,
    )
    # The members are scattered over the heap, so each row of the page can be
    # on its own heap page: the bound is the page, never the table.
    check(
        f"in at most one heap page per member plus the index descent "
        f"({_buffers(after)} <= {PAGE + 4})",
        _buffers(after) <= PAGE + 4,
        after.text,
    )
    # Whether the id page also skips the heap depends on the visibility map,
    # which a VACUUM can only set when no other session's snapshot is older —
    # a fact about the host's other work, not about the index. The plan shape
    # is the index's to decide.
    check(
        "and the id page is an index-only scan of the roster index, within the "
        f"same bound ({_buffers(after_ids)})",
        "Index Only Scan using idx_membership_org_state" in after_ids.text
        and _buffers(after_ids) <= PAGE + 4,
        after_ids.text,
    )
    mine = await _user_memberships(db, late_user)
    check(
        "a user's memberships are read through idx_membership_user",
        "idx_membership_user" in _indexes_used(mine),
        mine.text,
    )
    raised: DatabaseError | None = None
    try:
        # authority-write: the duplicate must reach the database to show the
        # rebuilt index refusing it
        await db.execute(
            f"INSERT INTO {MEMBERSHIPS} (user_id, org_id, state, is_default, "  # noqa: S608 — table name from the model
            "created_at, updated_at) VALUES ($1, $2, 'active', FALSE, now(), now())",
            late_user,
            late_id,
        )
    except DatabaseError as exc:
        raised = exc
    check(
        "a second membership of one user in one organization is refused",
        raised is not None and "idx_membership_org_state" in str(raised),
        repr(raised),
    )
    mapped = _integrity_refusal(raised) if isinstance(raised, IntegrityError) else None
    check(
        "and read as the service's already-a-member refusal",
        mapped is not None and "already a member" in str(mapped),
        repr(mapped),
    )
    again = await SchemaRepairer.plan(db, Membership)
    check("the repaired table plans no drift", not again.has_drift, repr(again))


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        print("\n── declared uniques added, reordered, withdrawn ──")
        await test_generic_uniques(db)
        print("\n── a unique existing rows violate is refused by name ──")
        await test_duplicates_are_refused(db)
        print("\n── the roster's key is organization-first ──")
        await test_roster_flip(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
