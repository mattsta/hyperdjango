"""The organization tables carry the indexes their reads walk, and no redundant ones.

# hyper-test: db_isolated

Run: uv run hyper-test orgs_schema_roster_index

What was wrong
--------------
The roster reads one organization's members in user order
(``WHERE org_id = $1 [AND user_id > $after] ORDER BY user_id LIMIT n``), and no
index had that order: ``hyper_memberships`` carried ``UNIQUE (user_id,
org_id)``, ``(org_id, state)``, and single-column indexes on both ``user_id``
and ``org_id``. The planner either walked the unique index in user order,
filtering every OTHER organization's memberships until it had collected a page
— a late-joining organization's first page cost what the whole table below its
members cost, and grew with the table rather than with the organization — or
read every member of the organization and sorted them. Meanwhile the two
single-column indexes were prefixes of the unique and of ``(org_id, state)``:
two index writes on every membership insert that no read needed. The same held
for ``org_id`` alone on the invitations and on every API-key table (a prefix of
``(org_id, id)`` / ``(org_id, created_by_user_id)``), and for ``key_hash``,
which carried a second btree beside its own UNIQUE constraint. "Which
invitations can still be accepted" had no index of its own, so the listing and
the seat reservation walked every invitation the organization ever issued.

What this proves
----------------
On a table shaped the old way (the redundant indexes present, the roster index
on ``(org_id, state)``) and holding 30 organizations' worth of members below a
late organization's 2,000, the roster page's buffers are measured with
``EXPLAIN (ANALYZE, BUFFERS)``; the additive schema repair then rebuilds the
roster index to ``(org_id, user_id) INCLUDE (state)`` and drops the redundant
per-field indexes, and the same page is read through the rebuilt index in a
handful of buffers — at least four times fewer. Likewise the live-invitation
listing among 20,000 finished invitations is read through the partial
``idx_org_invite_live`` after the repair adds it, in fewer buffers than
before. A fresh key table has no ``org_id`` or ``key_hash`` index of its own,
and one carrying them from an older release has them dropped by the repair.

Measured: roster page 83 -> 4 buffers, live-invitation page 285 -> 2.

Peak RSS: 147 MB (measured); the tens of thousands of rows are generated
inside PostgreSQL, never in this process.
"""

from __future__ import annotations

import asyncio

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, ExplainResult, set_db
from hyperdjango.migrations import CreateIndex, SchemaRepairer
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    OrgInvite,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.orgs.roster import ROSTER_ORDER
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

MEMBERSHIPS = Membership._meta.table
INVITES = OrgInvite._meta.table
KEY_TABLE = "orgs_roster_index_keys"
EARLY_ORGS = 30
USERS = 30_000
LATE_MEMBERS = 2_000
PAGE = 50
FINISHED_INVITES = 20_000
LIVE_INVITES = 5


class RosterIndexKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete key table: every index on it comes from the mixins."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-roster-index-secret-0123456789", version=1)]
        key_display_prefix = "sk_roster_"

    id: int = Field(primary_key=True, auto=True)


async def _index_names(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() "
        "AND tablename = $1",
        table,
    )
    return {str(row["indexname"]) for row in rows}


def _buffers(result: ExplainResult) -> int:
    plan = result.plan
    assert plan is not None
    return plan.shared_hit_blocks + plan.shared_read_blocks


def _indexes_used(result: ExplainResult) -> set[str]:
    return {node.index_name for node in result.index_scans if node.index_name}


async def _roster_page(db: Database, org_id: int) -> ExplainResult:
    """The roster's first page, exactly as ``orgs.roster.roster`` asks for it."""
    compiled = (
        Membership.objects.using(db)
        .filter(org_id=org_id)
        .order_by(*ROSTER_ORDER)
        .limit(PAGE)
        .to_sql()
    )
    return await db.explain(compiled.sql, *compiled.params, analyze=True, buffers=True)


async def _live_invite_page(db: Database, org_id: int) -> ExplainResult:
    """The default invitation listing: live ones, newest first."""
    compiled = (
        OrgInvite.objects.using(db)
        .filter(org_id=org_id, accepted_at__isnull=True, revoked_at__isnull=True)
        .order_by("-id")
        .limit(PAGE)
        .to_sql()
    )
    return await db.explain(compiled.sql, *compiled.params, analyze=True, buffers=True)


async def _populate(db: Database) -> int:
    """30 early organizations sharing the low user ids, and a late one whose
    2,000 members are the highest — generated inside PostgreSQL."""
    await db.execute(
        f"INSERT INTO {User._meta.table} (username, email, password_hash, "  # noqa: S608 — table name from the model
        "first_name, last_name, is_active, is_staff, is_superuser, "
        "created_at, updated_at) "
        "SELECT 'roster' || g, '', '', '', '', TRUE, FALSE, FALSE, now(), now() "
        "FROM generate_series(1, $1) AS g",
        USERS,
    )
    for n in range(EARLY_ORGS):
        # authority-write: fixture organizations; this file tests the roster index at scale, not how one is created
        await Organization.objects.using(db).create(slug=f"early-{n}", name="Early")
    # authority-write: a fixture organization; this file tests the roster index at scale, not how one is created
    late = await Organization.objects.using(db).create(slug="late", name="Late")
    orgs = (
        await Organization.objects.using(db)
        .order_by("id")
        .values_list("id", flat=True)
        .all()
    )
    first_org = orgs[0]
    # Shaped the way a table grows: organizations are created over time and
    # their members join after them, so each early organization's members are
    # one contiguous run of user ids, and the late organization's 2,000 are
    # the newest users of all.
    early_users = USERS - LATE_MEMBERS
    per_org = early_users // EARLY_ORGS
    # authority-write: the roster's index is measured against a table shaped
    # like production's, which no single authority call can build at this size
    await db.execute(
        f"INSERT INTO {MEMBERSHIPS} (user_id, org_id, state, is_default, "  # noqa: S608 — table name from the model
        "created_at, updated_at) "
        "SELECT u.id, CASE WHEN u.rn > $1 THEN $2 "
        "  ELSE $3 + LEAST((u.rn - 1) / $4, $5 - 1) END, "
        "  'active', FALSE, now(), now() "
        f"FROM (SELECT id, row_number() OVER (ORDER BY id) AS rn "
        f"      FROM {User._meta.table} WHERE username LIKE 'roster%') AS u "
        "ORDER BY u.id",
        early_users,
        late.id,
        first_org,
        per_org,
        EARLY_ORGS,
    )
    await db.execute(f"VACUUM ANALYZE {MEMBERSHIPS}")
    return late.id


async def _shape_memberships_the_old_way(db: Database) -> None:
    """The index set an earlier release created on hyper_memberships."""
    await db.execute("DROP INDEX idx_membership_org_state")
    await db.execute("DROP INDEX idx_membership_user")
    await db.execute(
        f"ALTER TABLE {MEMBERSHIPS} ADD CONSTRAINT "
        f"{MEMBERSHIPS}_user_id_org_id_key UNIQUE (user_id, org_id)"
    )
    for op in (
        CreateIndex(
            table=MEMBERSHIPS,
            name="idx_membership_org_state",
            columns=["org_id", "state"],
        ),
        CreateIndex(
            table=MEMBERSHIPS, name=f"idx_{MEMBERSHIPS}_user_id", columns=["user_id"]
        ),
        CreateIndex(
            table=MEMBERSHIPS, name=f"idx_{MEMBERSHIPS}_org_id", columns=["org_id"]
        ),
    ):
        await db.execute(op.up_sql())
    await db.execute(f"ANALYZE {MEMBERSHIPS}")


async def test_roster_page(db: Database, late_id: int) -> None:
    await _shape_memberships_the_old_way(db)
    before = await _roster_page(db, late_id)
    check(
        "the old schema returns the late organization's first page",
        before.plan is not None and before.plan.actual_rows == PAGE,
        before.text,
    )

    repair = await SchemaRepairer.repair(db, Membership)
    check(
        "the repair rebuilds the roster index",
        repair.rebuilt_indexes == ("idx_membership_org_state",),
        repr(repair),
    )
    check(
        "and drops the two per-field indexes the model withdrew",
        set(repair.dropped_indexes)
        == {f"idx_{MEMBERSHIPS}_user_id", f"idx_{MEMBERSHIPS}_org_id"},
        repr(repair),
    )
    check(
        "and drops the (user_id, org_id) constraint the unique roster index supersedes",
        repair.dropped_uniques == (f"{MEMBERSHIPS}_user_id_org_id_key",),
        repr(repair),
    )
    await db.execute(f"ANALYZE {MEMBERSHIPS}")
    names = await _index_names(db, MEMBERSHIPS)
    check(
        "memberships carry exactly the pk, the default partial, the unique "
        "roster index and the user index",
        names
        == {
            f"{MEMBERSHIPS}_pkey",
            "idx_membership_default",
            "idx_membership_org_state",
            "idx_membership_user",
        },
        repr(sorted(names)),
    )

    after = await _roster_page(db, late_id)
    check(
        "the page is read through the (org_id, user_id) roster index",
        "idx_membership_org_state" in _indexes_used(after),
        after.text,
    )
    check(
        "it returns the same page",
        after.plan is not None and after.plan.actual_rows == PAGE,
        after.text,
    )
    check(
        f"in a handful of buffers ({_buffers(after)}), independent of the table",
        _buffers(after) <= 12,
        after.text,
    )
    check(
        f"at least four times fewer than before ({_buffers(before)} -> "
        f"{_buffers(after)})",
        _buffers(before) >= 4 * _buffers(after),
        f"before:\n{before.text}\nafter:\n{after.text}",
    )


async def test_live_invites(db: Database, late_id: int) -> None:
    # authority-write: 20,000 finished invitations are the history the live
    # index exists to skip; no service call issues and ends that many
    await db.execute(
        f"INSERT INTO {INVITES} (org_id, email, token_hash, expires_at, "  # noqa: S608 — table name from the model
        "revoked_at, created_at, updated_at) "
        "SELECT $1, 'x' || g || '@example.test', 'finished-' || g, "
        "now() + interval '7 days', "
        "CASE WHEN g <= $3 THEN NULL ELSE now() END, now(), now() "
        "FROM generate_series(1, $2) AS g",
        late_id,
        FINISHED_INVITES + LIVE_INVITES,
        LIVE_INVITES,
    )
    await db.execute("DROP INDEX idx_org_invite_live")
    await db.execute(f"ANALYZE {INVITES}")
    before = await _live_invite_page(db, late_id)
    check(
        "without the live index the listing still finds the live invitations",
        before.plan is not None and before.plan.actual_rows == LIVE_INVITES,
        before.text,
    )

    plan = await SchemaRepairer.plan(db, OrgInvite)
    check(
        "the repair plans the missing live-invitation index",
        any("idx_org_invite_live" in d for d in plan.index_descriptions),
        repr(plan.index_descriptions),
    )
    await SchemaRepairer.apply(db, plan)
    await db.execute(f"ANALYZE {INVITES}")
    after = await _live_invite_page(db, late_id)
    check(
        "the listing is read through idx_org_invite_live",
        "idx_org_invite_live" in _indexes_used(after),
        after.text,
    )
    check(
        f"in fewer buffers than before ({_buffers(before)} -> {_buffers(after)})",
        _buffers(after) < _buffers(before) and _buffers(after) <= 12,
        f"before:\n{before.text}\nafter:\n{after.text}",
    )
    names = await _index_names(db, INVITES)
    check(
        "invitations carry no org_id index of their own",
        f"idx_{INVITES}_org_id" not in names,
        repr(sorted(names)),
    )


async def test_key_table(db: Database) -> None:
    await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
    await create_table_for_model(RosterIndexKey, db=db)
    names = await _index_names(db, KEY_TABLE)
    check(
        "a fresh key table has no org_id or key_hash index beside the ones "
        "that cover them",
        f"idx_{KEY_TABLE}_org_id" not in names
        and f"idx_{KEY_TABLE}_key_hash" not in names
        and f"{KEY_TABLE}_key_hash_key" in names,
        repr(sorted(names)),
    )
    for column in ("org_id", "key_hash"):
        op = CreateIndex(
            table=KEY_TABLE, name=f"idx_{KEY_TABLE}_{column}", columns=[column]
        )
        await db.execute(op.up_sql())
    repair = await SchemaRepairer.repair(db, RosterIndexKey)
    check(
        "a key table from an older release has both dropped by the repair",
        set(repair.dropped_indexes)
        == {f"idx_{KEY_TABLE}_org_id", f"idx_{KEY_TABLE}_key_hash"},
        repr(repair),
    )
    await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        late_id = await _populate(db)

        print("\n── the roster page walks one page of one organization ──")
        await test_roster_page(db, late_id)
        print("\n── the live invitations are read without the history ──")
        await test_live_invites(db, late_id)
        print("\n── key tables carry no redundant index ──")
        await test_key_table(db)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
