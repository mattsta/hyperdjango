# hyper-test: db_isolated
"""What OrgAPIKeyAuth may answer from memory, and what it must always redo.

The middleware memoized what a verified key authorizes but not the step that
names it. Turning a raw key into the stored hash it refers to is a signed-token
decode, and for a valid key that decode was the most expensive thing on the
request — several times the lookup it feeds — so the caller a cache exists for,
a machine client presenting one key thousands of times a second, paid it on
every single call. The cache said "zero queries" and meant it, and the request
was still dominated by arithmetic over a string the process had already decoded
moments earlier.

Memoizing that step is only safe if the refusals stay exactly where they were.
A forged key must still be refused for the price of the decode that failed,
reaching no database and leaving nothing behind in either map, or a credential
sweep becomes a way to fill memory. A well-signed key that names no row must
leave nothing behind either — a caller holding the signing secret can mint
those without limit. And a revocation must drop the memo along with the
verification, so the two maps have one lifetime rather than two.

Two more things the caches got wrong. An expired key was refused on every
request from its cached expiry, correctly, but the entry stayed in the map: the
eviction walk protects an entry that traffic keeps reading, so a client
hammering a dead key held a slot against keys that still worked, for as long as
it kept trying. And the role cache had no cap at all — one entry per (member,
organization) pair the process had ever seen, in a number no operator could see
or set.

This proves: a repeat call derives no hash and asks no question; a forgery and
a well-signed unknown are memoized by neither map; a revocation drops both; an
expired key's entry is gone after the refusal it causes; and the role cache
stops growing at its ceiling while keeping the pairs traffic is using.

Run: uv run hyper-test orgs_api_key_cache
"""

import asyncio
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import (
    _KEY_CACHE_MAX_ENTRIES,
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
)
from hyperdjango.orgs.models import (
    Membership,
    Organization,
    drop_org_tables,
    ensure_org_tables,
)
from hyperdjango.request import Request
from hyperdjango.signing import SigningKey
from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "oakc_test_keys"

# Long enough that nothing here can pass by expiry instead of by the behaviour
# under test. The one check that wants an expiry to elapse uses the key's own
# expires_at, which is independent of this.
CACHE_TTL_SECONDS = 600.0

# The key's own expiry, and how long to wait for it. Short enough not to slow
# the suite, long enough that the first request is comfortably inside it on a
# loaded machine.
KEY_LIFETIME_SECONDS = 2.0
WAIT_PAST_EXPIRY_SECONDS = 2.4


@dataclass(slots=True)
class _Counter:
    """A count the model's overridden classmethod bumps from a class scope.

    A module-level object rather than a class attribute on the model: the model
    metaclass reads the class body, and a bare counter there is one more thing
    it would have to be told to ignore.
    """

    n: int = 0

    def bump(self) -> None:
        self.n += 1

    def reset(self) -> None:
        self.n = 0


_DECODES = _Counter()

# Returned by the role cache's builder so a check can tell a hit from a miss
# without reaching into the map.
_ROLES_REBUILT = frozenset({"__rebuilt__"})


class CacheKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete key model, counting its signature decodes."""

    class Meta:
        table = TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-api-key-cache-secret-0123456789", version=1)]
        key_display_prefix = "sk_oakc_"

    id: int = Field(primary_key=True, auto=True)

    @classmethod
    def reference_hash(cls, raw_key: str) -> str | None:
        """Count every signature decode, so a test can see one that was skipped.

        This is the step the memo exists to avoid. Counting it is how a check
        states "the repeat caller did not pay for this again" as an outcome
        rather than as a timing.
        """
        _DECODES.bump()
        return super().reference_hash(raw_key)


class CountingDatabase(Database):
    """Database that counts every statement, so "no query" is a measurement."""

    queries = 0

    async def query(self, sql, *args):
        CountingDatabase.queries += 1
        return await super().query(sql, *args)

    async def execute(self, sql, *args):
        CountingDatabase.queries += 1
        return await super().execute(sql, *args)

    async def query_one(self, sql, *args):
        CountingDatabase.queries += 1
        return await super().query_one(sql, *args)

    async def query_val(self, sql, *args):
        CountingDatabase.queries += 1
        return await super().query_val(sql, *args)


async def _echo(request):
    """Terminal middleware link: hands back the request it was given."""
    return request


def _request(raw_key: str) -> Request:
    return Request(method="GET", path="/machine", headers={"x-api-key": raw_key})


async def _status(mw, raw_key: str) -> int:
    """Drive one request and report the refusal status, or 200 for a pass."""
    try:
        await mw(_request(raw_key), _echo)
    except HTTPException as exc:
        return exc.status_code
    return 200


def _reset() -> None:
    _DECODES.reset()
    CountingDatabase.queries = 0


async def main() -> bool:
    db = CountingDatabase(DB_URL, max_size=3)
    await db.connect()
    set_db(db)

    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(CacheKey, db=db)

        member = await User.objects.create(
            username="machine", email="machine@example.com", password_hash="x"
        )
        # authority-write: a fixture organization; this file tests the key cache, not how one is created
        org = await Organization.objects.create(slug="acme", name="Acme")
        # A key acts as its creator, and only while the creator is an ACTIVE
        # member: without a membership row the key is refused.
        # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
        await Membership.objects.create(user_id=member.id, org_id=org.id)
        # The creating member's roles come from RBAC; a real role makes the
        # role cache behave as it does in production rather than short-circuit.
        checker = PermissionChecker(db)
        role = await checker.ensure_group("svc", tenant=TenantKey.org(org.id))
        await checker.grant_role(member.id, role, tenant=TenantKey.org(org.id))

        issued = await CacheKey.generate(
            org_id=org.id,
            created_by_user_id=member.id,
            name="ci",
            scopes="read,write",
        )
        raw_key = issued.raw_key

        mw = OrgAPIKeyAuth(
            model=CacheKey, cache_ttl_seconds=CACHE_TTL_SECONDS, touch=False, db=db
        )

        print("\n── A repeat caller pays for neither half of verification ──")
        first = _request(raw_key)
        await mw(first, _echo)
        check(
            "the first request authenticates",
            first.api_principal is not None and first.api_principal.org_id == org.id,
            repr(first.api_principal),
        )

        _reset()
        repeats = [_request(raw_key) for _ in range(5)]
        for req in repeats:
            await mw(req, _echo)
        check(
            "five repeat requests derive no reference hash",
            _DECODES.n == 0,
            f"decodes={_DECODES.n}",
        )
        check(
            "five repeat requests ask the database nothing",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        check(
            "the memoized answer is the same answer",
            all(
                r.api_principal is not None
                and r.api_principal.org_id == org.id
                and r.api_principal.user_id == member.id
                and r.api_principal.scopes == frozenset({"read", "write"})
                and r.api_principal.org_roles == frozenset({"svc"})
                for r in repeats
            ),
            repr(repeats[0].api_principal),
        )

        print("\n── A forgery is refused, memoized by neither map ──")
        forged = "sk_oakc_" + "A" * 48
        fresh = OrgAPIKeyAuth(
            model=CacheKey, cache_ttl_seconds=CACHE_TTL_SECONDS, touch=False, db=db
        )
        _reset()
        first_status = await _status(fresh, forged)
        second_status = await _status(fresh, forged)
        check(
            "a forged key is refused 401 both times",
            first_status == 401 and second_status == 401,
            f"{first_status}, {second_status}",
        )
        check(
            "a forged key costs no query",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        check(
            "a forged key is not memoized: the second attempt decodes again",
            _DECODES.n == 2,
            f"decodes={_DECODES.n}",
        )
        check(
            "a forged key left no entry in the raw-key map",
            len(fresh._raw_hashes._entries) == 0,
            f"entries={len(fresh._raw_hashes._entries)}",
        )
        check(
            "a forged key left no entry in the verified map",
            len(fresh._verified._entries) == 0,
            f"entries={len(fresh._verified._entries)}",
        )

        print("\n── A well-signed key naming no row is memoized by neither ──")
        # Signed by this model's own key, so the pre-check passes; the
        # reference it names was never issued, so no row matches its hash.
        phantom = "sk_oakc_" + CacheKey.token_engine().encode_ref(
            secrets.token_urlsafe(32)
        )
        _reset()
        phantom_first = await _status(fresh, phantom)
        queries_after_first = CountingDatabase.queries
        phantom_second = await _status(fresh, phantom)
        check(
            "a well-signed unknown key is refused 401 both times",
            phantom_first == 401 and phantom_second == 401,
            f"{phantom_first}, {phantom_second}",
        )
        check(
            "it is re-decoded on the second attempt, not memoized",
            _DECODES.n == 2,
            f"decodes={_DECODES.n}",
        )
        check(
            "it is looked up again on the second attempt",
            CountingDatabase.queries > queries_after_first,
            f"{queries_after_first} then {CountingDatabase.queries}",
        )
        check(
            "it left no entry in the raw-key map",
            len(fresh._raw_hashes._entries) == 0,
            f"entries={len(fresh._raw_hashes._entries)}",
        )
        check(
            "it left no entry in the verified map",
            len(fresh._verified._entries) == 0,
            f"entries={len(fresh._verified._entries)}",
        )

        print("\n── Revocation drops both maps, not just the verified one ──")
        # mw still holds this key warm in both maps from the section above.
        _reset()
        await CacheKey.deactivate(issued.instance.id, db=db)
        after_revoke = await _status(mw, raw_key)
        check(
            "the revoked key is refused on the very next request",
            after_revoke == 401,
            f"status={after_revoke}",
        )
        check(
            "the raw-key memo went with it: the next attempt decodes again",
            _DECODES.n >= 1,
            f"decodes={_DECODES.n}",
        )

        print("\n── An expired key's entry does not outlive the refusal ──")
        expiring = await CacheKey.generate(
            org_id=org.id,
            created_by_user_id=member.id,
            name="short",
            scopes="read",
            expires_at=datetime.now(UTC) + timedelta(seconds=KEY_LIFETIME_SECONDS),
        )
        live_status = await _status(mw, expiring.raw_key)
        check(
            "the key works while it is live",
            live_status == 200,
            f"status={live_status}",
        )
        await asyncio.sleep(WAIT_PAST_EXPIRY_SECONDS)

        _reset()
        expired_first = await _status(mw, expiring.raw_key)
        queries_from_cache = CountingDatabase.queries
        check(
            "the expired key is refused 401",
            expired_first == 401,
            f"status={expired_first}",
        )
        check(
            "that refusal came from the cached expiry, costing no query",
            queries_from_cache == 0,
            f"queries={queries_from_cache}",
        )
        _reset()
        expired_second = await _status(mw, expiring.raw_key)
        check(
            "the second attempt is refused too",
            expired_second == 401,
            f"status={expired_second}",
        )
        check(
            "the entry was evicted: the second attempt re-verifies",
            CountingDatabase.queries >= 1,
            f"queries={CountingDatabase.queries}",
        )

        print("\n── The role cache stops growing, and keeps what traffic uses ──")
        roles_mw = OrgAPIKeyAuth(
            model=CacheKey, cache_ttl_seconds=CACHE_TTL_SECONDS, touch=False, db=db
        )
        hot = (1, 1)
        hot_roles = frozenset({"hot"})
        await roles_mw._roles.get(hot, lambda: hot_roles)
        overflow = _KEY_CACHE_MAX_ENTRIES + 1000
        for i in range(overflow):
            await roles_mw._roles.get((2, i), lambda: frozenset({"cold"}))
            if i % 50 == 0:
                # What a hot pair looks like: read on its own account while the
                # cold ones arrive. Its value is already cached, so this is a
                # hit unless eviction has taken it.
                await roles_mw._roles.get(hot, lambda: _ROLES_REBUILT)
        check(
            "the role cache never exceeds its ceiling",
            len(roles_mw._roles._entries) <= _KEY_CACHE_MAX_ENTRIES,
            f"entries={len(roles_mw._roles._entries)} after {overflow} distinct pairs",
        )
        still_hot = await roles_mw._roles.get(hot, lambda: _ROLES_REBUILT)
        check(
            "a continuously-read pair survives the overflow",
            still_hot == hot_roles,
            f"got {still_hot!r}",
        )

        return finish()
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
