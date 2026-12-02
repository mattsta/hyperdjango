"""Tests for hyperdjango.orgs.models — the organization membership tables.

Proves against a real database:
  1. ensure_org_tables() creates every table and is idempotent
  2. (user_id, org_id) is unique — one membership per user per organization
  3. At most one default membership per user (partial unique index)
  4. Deleting an organization cascades to memberships, invites, subscription
  5. MembershipState round-trips through the database as an enum instance
  6. The settings dict field round-trips as JSONB, including omission
  7. drop_org_tables() removes everything in FK-safe order

Run: uv run python scripts/test_orgs_models.py
"""

# hyper-test: db_isolated

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()


@dataclass(slots=True, frozen=True)
class _InviteReading:
    """The three columns invite_state reads, without a row behind them."""

    accepted_at: datetime | None
    revoked_at: datetime | None
    expires_at: datetime


async def _table_exists(db, table: str) -> bool:
    rows = await db.query("SELECT to_regclass($1) AS oid", table)
    return rows[0]["oid"] is not None


async def _fails(coro) -> Exception | None:
    """Await ``coro`` and return the exception it raised, or None."""
    try:
        await coro
    except Exception as exc:
        return exc
    return None


async def main() -> bool:
    from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
    from hyperdjango.database import Database, set_db
    from hyperdjango.orgs.lifecycle import in_service
    from hyperdjango.orgs.models import (
        ORG_MODELS,
        Membership,
        MembershipState,
        Organization,
        OrgInvite,
        SubscriptionPeriod,
        SubscriptionState,
        drop_org_tables,
        ensure_org_tables,
        invite_state,
    )

    db = Database(DB_URL, max_size=3)
    await db.connect()
    set_db(db)

    try:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        # Organizations reference hyper_users / hyper_groups, so RBAC first.
        await ensure_rbac_tables(db)

        print("\n── Table creation ──")
        await ensure_org_tables(db)
        for model_cls in ORG_MODELS:
            table = model_cls._meta.table
            check(f"{table} created", await _table_exists(db, table))

        # Idempotent: a second call must not raise and must not disturb rows.
        await ensure_org_tables(db)
        check(
            "ensure_org_tables is idempotent",
            await _table_exists(db, "hyper_memberships"),
        )

        idx = await db.query(
            "SELECT indexname FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'hyper_memberships'"
        )
        names = {r["indexname"] for r in idx}
        check(
            "partial default index present",
            "idx_membership_default" in names,
            str(names),
        )
        check(
            "org/state index present", "idx_membership_org_state" in names, str(names)
        )

        # ── Fixtures ──
        user_a = await User.objects.create(
            username="orgs_a", email="a@example.test", password_hash="x"
        )
        user_b = await User.objects.create(
            username="orgs_b", email="b@example.test", password_hash="x"
        )
        # authority-write: the model's own table is under test here, written the way the database sees it
        org1 = await Organization.objects.create(slug="acme", name="Acme")
        # authority-write: the model's own table is under test here, written the way the database sees it
        org2 = await Organization.objects.create(slug="globex", name="Globex")

        print("\n── Organization columns ──")
        check(
            "slug unique enforced",
            # authority-write: the refused duplicate IS the assertion about UNIQUE (slug)
            await _fails(Organization.objects.create(slug="acme", name="Acme Dup"))
            is not None,
        )
        check("is_personal defaults False", org1.is_personal is False)
        check("a new organization is in service", await in_service(db, org1.id))

        columns = await db.query(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'hyper_organizations'"
        )
        check(
            "organizations are flat: there is no parent_id column",
            "parent_id" not in {row["column_name"] for row in columns},
        )

        print("\n── settings dict round-trip ──")
        payload = {
            "theme": "dark",
            "seats_hint": 12,
            "beta": True,
            "nested": {"k": [1, 2]},
        }
        org1.settings = payload
        # authority-write: the JSONB round trip of the model's own save is under test
        await org1.save()
        reloaded = await Organization.objects.get(id=org1.id)
        check(
            "settings is a dict after reload",
            isinstance(reloaded.settings, dict),
            type(reloaded.settings).__name__,
        )
        check(
            "settings round-trips exactly",
            reloaded.settings == payload,
            str(reloaded.settings),
        )
        check("omitted settings defaults to {}", org2.settings == {})
        # authority-write: a raw INSERT omitting settings is how the column's db_default is proven
        raw_ok = await _fails(
            db.execute(
                "INSERT INTO hyper_organizations (slug, name) VALUES ($1, $2)",
                "raw-insert",
                "Raw",
            )
        )
        check(
            "raw INSERT omitting settings succeeds (db_default)",
            raw_ok is None,
            str(raw_ok),
        )

        print("\n── Membership uniqueness ──")
        # authority-write: the subject is the table's own constraint, so the row is
        # written the way the database sees it
        m_a1 = await Membership.objects.create(user_id=user_a.id, org_id=org1.id)
        check("membership created", m_a1.id is not None)
        # authority-write: the subject is the table's own constraint, so the row is
        # written the way the database sees it
        dup = await _fails(Membership.objects.create(user_id=user_a.id, org_id=org1.id))
        check("(user_id, org_id) unique enforced", dup is not None)
        # The same user in a different org, and a different user in the same org,
        # must both be allowed.
        # authority-write: the subject is the table's own constraint, so the row is
        # written the way the database sees it
        m_a2 = await Membership.objects.create(user_id=user_a.id, org_id=org2.id)
        # authority-write: the subject is the table's own constraint, so the row is
        # written the way the database sees it
        m_b1 = await Membership.objects.create(user_id=user_b.id, org_id=org1.id)
        check("same user, other org allowed", m_a2.id is not None)
        check("other user, same org allowed", m_b1.id is not None)

        print("\n── MembershipState enum round-trip ──")
        check(
            "state defaults to ACTIVE instance",
            m_a1.state is MembershipState.ACTIVE,
            repr(m_a1.state),
        )
        stored = await db.query(
            "SELECT state FROM hyper_memberships WHERE id = $1", m_a1.id
        )
        check(
            "state stored as its string value",
            stored[0]["state"] == "active",
            str(stored[0]["state"]),
        )
        for state in MembershipState:
            # authority-write: every MembershipState value is written directly to prove
            # the column round-trips; no service call transitions to all of them
            await db.execute(
                "UPDATE hyper_memberships SET state = $1 WHERE id = $2",
                state.value,
                m_a1.id,
            )
            back = await Membership.objects.get(id=m_a1.id)
            check(
                f"{state.value} loads as MembershipState",
                back.state is state,
                repr(back.state),
            )
        # authority-write: restores the state the round-trip loop moved; the authority
        # has no call that sets a state back by row id
        await db.execute(
            "UPDATE hyper_memberships SET state = $1 WHERE id = $2",
            MembershipState.ACTIVE.value,
            m_a1.id,
        )

        print("\n── One default membership per user ──")
        # authority-write: proving the partial unique index refuses a second default
        # means writing the row the authority would never write
        await db.execute(
            "UPDATE hyper_memberships SET is_default = TRUE WHERE id = $1", m_a1.id
        )
        # authority-write: the refused write IS the assertion about the index
        second_default = await _fails(
            db.execute(
                "UPDATE hyper_memberships SET is_default = TRUE WHERE id = $1", m_a2.id
            )
        )
        check("second default for same user refused", second_default is not None)
        # The index is partial on is_default, so a different user may also have one,
        # and many non-default rows per user stay legal.
        # authority-write: the same write for a different user must be allowed, which is
        # what makes the index partial rather than global
        other_default = await _fails(
            db.execute(
                "UPDATE hyper_memberships SET is_default = TRUE WHERE id = $1", m_b1.id
            )
        )
        check(
            "default for a different user allowed",
            other_default is None,
            str(other_default),
        )
        non_default = await db.query(
            "SELECT COUNT(*) AS n FROM hyper_memberships "
            "WHERE user_id = $1 AND NOT is_default",
            user_a.id,
        )
        check("non-default rows unconstrained", non_default[0]["n"] == 1)

        print("\n── Invites and subscription ──")
        # authority-write: the subject is the table's own constraint, so the row is
        # written the way the database sees it
        invite = await OrgInvite.objects.create(
            org_id=org1.id,
            email="invitee@example.test",
            token_hash="hash-1",
            invited_by_user_id=user_a.id,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
        check("invite created", invite.id is not None)
        check("a future expiry reads pending", invite_state(invite) == "pending")
        naive = _InviteReading(
            accepted_at=None,
            revoked_at=None,
            expires_at=datetime(2000, 1, 1, 12, 0),
        )
        refused = None
        try:
            invite_state(naive)
        except ValueError as exc:
            refused = exc
        check(
            "a naive expires_at is refused, never read as UTC",
            refused is not None and "naive" in str(refused),
            repr(refused),
        )
        check(
            "token_hash unique enforced",
            await _fails(
                # authority-write: the subject is the table's own constraint, so the row
                # is written the way the database sees it
                OrgInvite.objects.create(
                    org_id=org1.id,
                    email="other@example.test",
                    token_hash="hash-1",
                    invited_by_user_id=user_a.id,
                    expires_at=datetime.now(UTC) + timedelta(days=7),
                )
            )
            is not None,
        )

        # authority-write: the subject is the table's own constraint, so the row is
        # written the way the database sees it
        sub = await SubscriptionPeriod.objects.create(
            org_id=org1.id, plan="pro", seats=5, valid_from=datetime.now(UTC)
        )
        check("subscription period created", sub.id is not None)
        check(
            "subscription state defaults active",
            sub.state is SubscriptionState.ACTIVE,
        )
        check(
            "one period at a time per org enforced by the database",
            await _fails(
                # authority-write: the subject is the table's own constraint, so the
                # row is written the way the database sees it
                SubscriptionPeriod.objects.create(
                    org_id=org1.id, plan="team", valid_from=datetime.now(UTC)
                )
            )
            is not None,
        )
        check(
            "a trial period with no end is refused by the database",
            await _fails(
                # authority-write: the subject is the table's own constraint, so the
                # row is written the way the database sees it
                SubscriptionPeriod.objects.create(
                    org_id=org2.id,
                    plan="team",
                    state=SubscriptionState.TRIALING,
                    valid_from=datetime.now(UTC),
                )
            )
            is not None,
        )

        print("\n── FK cascade on organization delete ──")
        # authority-write: the foreign-key cascade on a deleted organization is under test
        await db.execute("DELETE FROM hyper_organizations WHERE id = $1", org1.id)
        left_m = await db.query(
            "SELECT COUNT(*) AS n FROM hyper_memberships WHERE org_id = $1", org1.id
        )
        left_i = await db.query(
            "SELECT COUNT(*) AS n FROM hyper_org_invites WHERE org_id = $1", org1.id
        )
        left_s = await db.query(
            "SELECT COUNT(*) AS n FROM hyper_subscription_periods WHERE org_id = $1",
            org1.id,
        )
        check("memberships cascaded away", left_m[0]["n"] == 0)
        check("invites cascaded away", left_i[0]["n"] == 0)
        check("subscription cascaded away", left_s[0]["n"] == 0)
        # Other organizations' rows are untouched.
        survivors = await db.query(
            "SELECT COUNT(*) AS n FROM hyper_memberships WHERE org_id = $1", org2.id
        )
        check("other org's memberships survive", survivors[0]["n"] == 1)

        print("\n── User delete cascades memberships ──")
        await db.execute("DELETE FROM hyper_users WHERE id = $1", user_b.id)
        gone = await db.query(
            "SELECT COUNT(*) AS n FROM hyper_memberships WHERE user_id = $1", user_b.id
        )
        check("memberships of a deleted user cascade", gone[0]["n"] == 0)

        print("\n── drop_org_tables ──")
        await drop_org_tables(db)
        for model_cls in ORG_MODELS:
            table = model_cls._meta.table
            check(f"{table} dropped", not await _table_exists(db, table))

        print(f"\n{'=' * 50}")
        return finish()
    finally:
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def _main() -> bool:
    return asyncio.run(main())


if __name__ == "__main__":
    run_main(_main)
