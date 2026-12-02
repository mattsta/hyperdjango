"""The organization tables hold their own invariants, whoever writes the row.

# hyper-test: db_isolated

Run: uv run hyper-test orgs_schema_checks

What was wrong
--------------
The slug grammar and "an invitation ends one way" lived only in the Python
that writes through the service. The database accepted ``Acme`` beside
``acme`` — two organizations whose names every host, header and tenant claim
reads as one, since the UNIQUE on ``slug`` compared bytes — and an invitation
both accepted AND withdrawn, whose state then depended on which column a
reader happened to check first (``invite_state`` says accepted, a listing
filtering ``revoked_at`` says withdrawn). A raw statement, a SQL console, a
restore or another service could write either.

What this proves
----------------
Freshly created tables carry ``hyper_organizations_slug_grammar``,
``hyper_org_slug_aliases_slug_grammar`` and ``hyper_org_invites_one_outcome``.
Written around the service, in SQL: an upper-case slug (so ``Acme`` beside
``acme``), a slug that is not a DNS label, and an upper-case alias are each
refused by the named constraint, while a valid slug is accepted; an invitation
marked accepted can not also be marked withdrawn, and one withdrawn can not be
accepted, while either alone is written; a subscription period with negative
seats is refused. A table created before the checks existed gains them from
the additive repair.

Peak RSS: 146 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio

from hyperdjango.auth.user import drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.migrations import SchemaRepairer
from hyperdjango.orgs.models import (
    Organization,
    OrgInvite,
    OrgSlugAlias,
    SubscriptionPeriod,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

ORGS = Organization._meta.table
ALIASES = OrgSlugAlias._meta.table
INVITES = OrgInvite._meta.table
PERIODS = SubscriptionPeriod._meta.table


async def _refusal(db: Database, sql: str, *params) -> str:
    """The database's refusal of ``sql``, or '' when it was written."""
    try:
        await db.execute(sql, *params)
    except DatabaseError as exc:
        return str(exc)
    return ""


async def _constraints(db: Database, table: str) -> set[str]:
    rows = await db.query(
        "SELECT conname FROM pg_constraint WHERE conrelid = to_regclass($1) "
        "AND contype = 'c'",
        table,
    )
    return {str(row["conname"]) for row in rows}


async def _new_org(db: Database, slug: str) -> str:
    # authority-write: the CHECK is proven by writing around the service
    return await _refusal(
        db,
        f"INSERT INTO {ORGS} (slug, name, created_at, updated_at) "  # noqa: S608 — table name from the model
        "VALUES ($1, 'Org', now(), now())",
        slug,
    )


async def test_constraints_exist(db: Database) -> None:
    check(
        "organizations carry the slug grammar",
        "hyper_organizations_slug_grammar" in await _constraints(db, ORGS),
    )
    check(
        "slug aliases carry the slug grammar",
        "hyper_org_slug_aliases_slug_grammar" in await _constraints(db, ALIASES),
    )
    check(
        "invitations carry the one-outcome check",
        "hyper_org_invites_one_outcome" in await _constraints(db, INVITES),
    )


async def test_slug_grammar(db: Database) -> None:
    check("a lower-case DNS label is written", await _new_org(db, "acme") == "")
    refused = await _new_org(db, "Acme")
    check(
        "'Acme' beside 'acme' is refused by the slug grammar",
        "hyper_organizations_slug_grammar" in refused,
        refused,
    )
    for bad in ("-acme", "acme-", "ac me", "acme\n", "acme_corp"):
        refused = await _new_org(db, bad)
        check(
            f"{bad[:20]!r} is refused by the slug grammar",
            "hyper_organizations_slug_grammar" in refused,
            refused,
        )
    org_id = await db.query_val(
        f"SELECT id FROM {ORGS} WHERE slug = 'acme'"  # noqa: S608 — table name from the model
    )
    refused = await _refusal(
        db,
        f"INSERT INTO {ALIASES} (org_id, slug, valid_from, created_at, updated_at) "  # noqa: S608 — table name from the model
        "VALUES ($1, 'OldName', now(), now(), now())",
        org_id,
    )
    check(
        "an upper-case alias is refused by the alias slug grammar",
        "hyper_org_slug_aliases_slug_grammar" in refused,
        refused,
    )


async def _new_invite(db: Database, org_id: int, token: str) -> int:
    # authority-write: the CHECK is proven by writing around the service
    await db.execute(
        f"INSERT INTO {INVITES} (org_id, email, token_hash, expires_at, "  # noqa: S608 — table name from the model
        "created_at, updated_at) "
        "VALUES ($1, 'a@example.test', $2, now() + interval '1 day', now(), now())",
        org_id,
        token,
    )
    return int(
        await db.query_val(
            f"SELECT id FROM {INVITES} WHERE token_hash = $1",  # noqa: S608 — table name from the model
            token,
        )
    )


async def test_one_outcome(db: Database) -> None:
    org_id = await db.query_val(
        f"SELECT id FROM {ORGS} WHERE slug = 'acme'"  # noqa: S608 — table name from the model
    )
    accepted = await _new_invite(db, org_id, "t-accepted")
    # authority-write: the CHECK is proven by writing around the service
    refused = await _refusal(
        db,
        f"UPDATE {INVITES} SET accepted_at = now() WHERE id = $1",  # noqa: S608 — table name from the model
        accepted,
    )
    check("an invitation is marked accepted", refused == "", refused)
    # authority-write: the CHECK is proven by writing around the service
    refused = await _refusal(
        db,
        f"UPDATE {INVITES} SET revoked_at = now() WHERE id = $1",  # noqa: S608 — table name from the model
        accepted,
    )
    check(
        "an accepted invitation can not also be withdrawn",
        "hyper_org_invites_one_outcome" in refused,
        refused,
    )

    withdrawn = await _new_invite(db, org_id, "t-withdrawn")
    # authority-write: the CHECK is proven by writing around the service
    refused = await _refusal(
        db,
        f"UPDATE {INVITES} SET revoked_at = now() WHERE id = $1",  # noqa: S608 — table name from the model
        withdrawn,
    )
    check("an invitation is withdrawn", refused == "", refused)
    # authority-write: the CHECK is proven by writing around the service
    refused = await _refusal(
        db,
        f"UPDATE {INVITES} SET accepted_at = now() WHERE id = $1",  # noqa: S608 — table name from the model
        withdrawn,
    )
    check(
        "a withdrawn invitation can not be accepted",
        "hyper_org_invites_one_outcome" in refused,
        refused,
    )


async def test_seats_not_negative(db: Database) -> None:
    org_id = await db.query_val(
        f"SELECT id FROM {ORGS} WHERE slug = 'acme'"  # noqa: S608 — table name from the model
    )
    # authority-write: the CHECK is proven by writing around the plan module
    refused = await _refusal(
        db,
        f"INSERT INTO {PERIODS} (org_id, plan, state, seats, external_ref, "  # noqa: S608 — table name from the model
        "valid_from, created_at, updated_at) "
        "VALUES ($1, 'pro', 'active', -5, '', now(), now(), now())",
        org_id,
    )
    check(
        "a period granting -5 seats is refused",
        "hyper_subscription_periods_seats" in refused,
        refused,
    )


async def test_repair_adds_the_checks(db: Database) -> None:
    for table, name in (
        (ORGS, "hyper_organizations_slug_grammar"),
        (ALIASES, "hyper_org_slug_aliases_slug_grammar"),
        (INVITES, "hyper_org_invites_one_outcome"),
    ):
        await db.execute(f"ALTER TABLE {table} DROP CONSTRAINT {name}")
    repairs = await SchemaRepairer.repair_all(
        db, [Organization, OrgSlugAlias, OrgInvite]
    )
    added = {name for repair in repairs for name in repair.added_checks}
    check(
        "the additive repair adds all three to tables created before them",
        {
            "hyper_organizations_slug_grammar",
            "hyper_org_slug_aliases_slug_grammar",
            "hyper_org_invites_one_outcome",
        }
        <= added,
        repr(added),
    )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)

        print("\n── the constraints are on the tables ──")
        await test_constraints_exist(db)
        print("\n── a slug is a lower-case DNS label, for every writer ──")
        await test_slug_grammar(db)
        print("\n── an invitation ends one way ──")
        await test_one_outcome(db)
        print("\n── seats are never negative ──")
        await test_seats_not_negative(db)
        print("\n── an older table is repaired ──")
        await test_repair_adds_the_checks(db)
    finally:
        await drop_org_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
