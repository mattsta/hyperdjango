"""An API key's expiry is a TIMESTAMPTZ instant, written and read as one.

# hyper-test: db_isolated

Run: uv run hyper-test orgs_schema_key_expiry

What was wrong
--------------
``SignedAPIKeyMixin.expires_at`` was declared ``str``, so every API-key table
on the platform — every organization key model, and every service's own —
stored the expiry as TEXT. ISO strings carrying different offsets do not order
as the instants they name (``2030-01-01T08:00:00+09:00`` sorts after
``2029-12-31T20:00:00-05:00`` though it is nine hours earlier), so no SQL could
list, count or purge expired keys without casting every row, and a row whose
text did not parse broke the cast; there was no index to use; every verify
parsed text; and the service's own comment claimed the column was a
timestamptz while writing ``isoformat()`` text into it.

What this proves
----------------
A key table created from the mixin has ``expires_at`` of type
``timestamp with time zone``. A key minted through the service with an expiry
in a named zone is stored as that instant and reads back as an aware datetime
equal to it; the audit row keeps the caller's zone. A naive datetime is refused
on write rather than guessed at. Stored expiries in different offsets order by
instant in SQL, and the operator surfaces' ``key_expired_sql`` counts exactly
the keys whose instant has passed — and names a TEXT column as the finding it
is rather than comparing text. Verification refuses a passed expiry and serves
a future one, and a rotation brings the replaced key's expiry forward as an
instant.

Peak RSS: 147 MB (measured) — a handful of rows.
"""

from __future__ import annotations

import asyncio
import zoneinfo
from datetime import UTC, datetime, timedelta, timezone

from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.metering import MeterEngine
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.orgs.models import drop_org_tables, ensure_org_tables
from hyperdjango.orgs.operator_reads import (
    EXPIRES_AT_TYPE,
    key_expired_sql,
    key_expiry_type,
)
from hyperdjango.orgs.policy import MembershipMode, OrgPolicy, SignupMode
from hyperdjango.orgs.service import OrgService, ensure_org_roles
from hyperdjango.signing import SigningKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core.coercion import format_datetime

DB_URL = isolated_database_url()
KEY_TABLE = "orgs_key_expiry_keys"
TOKYO = zoneinfo.ZoneInfo("Asia/Tokyo")

POLICY = OrgPolicy(
    membership=MembershipMode.MULTI,
    signup=SignupMode.OPEN,
    require_org=False,
    direct_add=True,
)


class ExpiryKey(OrgAPIKeyMixin, TimestampMixin):
    """A concrete key table: its expiry column comes from the signing mixin."""

    class Meta:
        table = KEY_TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-key-expiry-secret-0123456789", version=1)]
        key_display_prefix = "sk_exp_"

    id: int = Field(primary_key=True, auto=True)


async def test_column_and_mint(db: Database, service: OrgService, owner, org) -> None:
    check(
        "expires_at is a timestamp with time zone",
        await key_expiry_type(db, KEY_TABLE) == EXPIRES_AT_TYPE,
        await key_expiry_type(db, KEY_TABLE),
    )
    expiry = (datetime.now(TOKYO) + timedelta(days=2)).replace(microsecond=0)
    key, raw = await service.create_api_key(owner, org, name="zoned", expires_at=expiry)
    stored = await ExpiryKey.objects.using(db).filter(id=key.id).first()
    check(
        "the minted expiry reads back as an aware datetime",
        stored is not None
        and isinstance(stored.expires_at, datetime)
        and stored.expires_at.tzinfo is not None,
        repr(stored and stored.expires_at),
    )
    check(
        "equal to the instant the caller named",
        stored is not None and stored.expires_at == expiry,
        f"{stored and stored.expires_at!r} vs {expiry!r}",
    )
    audited = await db.query_val(
        "SELECT detail->>'expires_at' FROM hyper_activity_events "
        "WHERE verb = 'create_api_key' AND target_id = $1",
        str(key.id),
    )
    check(
        "the audit row keeps the caller's zone",
        audited == format_datetime(expiry),
        repr(audited),
    )
    check(
        "the key verifies while its expiry is ahead",
        await ExpiryKey.verify(raw, db=db) is not None,
    )


async def test_naive_is_refused(db: Database, org) -> None:
    refused = ""
    try:
        await ExpiryKey.generate(
            db=db,
            org_id=org.id,
            name="naive",
            expires_at=datetime(2031, 1, 1),  # noqa: DTZ001 — the refused input
        )
    except (DatabaseError, TypeError, ValueError) as exc:
        refused = str(exc)
    check("a naive expiry is refused on write", refused != "", refused)
    left = await ExpiryKey.objects.using(db).filter(name="naive").count()
    check("and no row is left behind", left == 0, str(left))


async def test_sql_orders_instants(db: Database, org) -> None:
    now = datetime.now(UTC)
    # Lexically "+09:00" text sorts after "-05:00" text for these two, though
    # the +09:00 instant is the earlier one — and the first has already passed.
    earlier = (now - timedelta(hours=1)).astimezone(timezone(timedelta(hours=9)))
    later = (now + timedelta(hours=1)).astimezone(timezone(timedelta(hours=-5)))
    first = await ExpiryKey.generate(
        db=db, org_id=org.id, name="earlier", expires_at=earlier
    )
    second = await ExpiryKey.generate(
        db=db, org_id=org.id, name="later", expires_at=later
    )
    check(
        "the two expiries' ISO texts order the wrong way round",
        earlier.isoformat() > later.isoformat(),
        f"{earlier.isoformat()} / {later.isoformat()}",
    )
    ordered = await db.query(
        f"SELECT id FROM {KEY_TABLE} WHERE id = ANY($1::int[]) "  # noqa: S608 — table name from the model
        "ORDER BY expires_at",
        [first.instance.id, second.instance.id],
    )
    check(
        "SQL orders them by instant",
        [row["id"] for row in ordered] == [first.instance.id, second.instance.id],
        repr(ordered),
    )
    expired = key_expired_sql(EXPIRES_AT_TYPE, "k.expires_at", "now()")
    names = await db.query(
        f"SELECT k.name FROM {KEY_TABLE} k WHERE k.is_active AND {expired} "  # noqa: S608 — table name from the model
        "ORDER BY k.name"
    )
    check(
        "the operators' expired-key predicate finds exactly the passed one",
        [row["name"] for row in names] == ["earlier"],
        repr(names),
    )
    check(
        "the passed key is refused by verification",
        await ExpiryKey.verify(first.raw_key, db=db) is None,
    )
    check(
        "the future one is served",
        await ExpiryKey.verify(second.raw_key, db=db) is not None,
    )
    try:
        key_expired_sql("text", "k.expires_at", "now()")
    except ValueError as exc:
        check(
            "a TEXT expiry column is named as a finding, not compared as text",
            "'text'" in str(exc) and EXPIRES_AT_TYPE in str(exc),
            str(exc),
        )
    else:
        check("a TEXT expiry column is named as a finding", False, "accepted")


async def test_rotation(db: Database, service: OrgService, owner, org) -> None:
    old, _raw = await service.create_api_key(owner, org, name="rotating")
    before = datetime.now(UTC)
    _new, _new_raw, replaced = await service.rotate_api_key(
        owner, org, old.id, overlap=timedelta(minutes=5)
    )
    stored = await ExpiryKey.objects.using(db).filter(id=old.id).first()
    check(
        "the replaced key's expiry is brought forward as an instant",
        stored is not None
        and isinstance(stored.expires_at, datetime)
        and before < stored.expires_at <= before + timedelta(minutes=6),
        repr(stored and stored.expires_at),
    )
    check(
        "the returned row carries the same instant",
        stored is not None and replaced.expires_at == stored.expires_at,
        f"{replaced.expires_at!r} vs {stored and stored.expires_at!r}",
    )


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
        engine = MeterEngine(db)
        await engine.ensure_tables()
        await ensure_org_roles(db)
        await create_table_for_model(ExpiryKey, db=db)
        service = OrgService(db, POLICY, engine=engine, api_key_model=ExpiryKey)
        owner = await User.objects.create(
            username="expiry_owner", email="eo@example.test", password_hash="x"
        )
        org = await service.create_org(owner, "expiry-org", "Expiry")

        print("\n── the column and a minted expiry ──")
        await test_column_and_mint(db, service, owner, org)
        print("\n── a naive datetime names no instant ──")
        await test_naive_is_refused(db, org)
        print("\n── SQL compares instants ──")
        await test_sql_orders_instants(db, org)
        print("\n── rotation ──")
        await test_rotation(db, service, owner, org)
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {KEY_TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
