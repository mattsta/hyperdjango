# hyper-test: db_isolated
"""Tests for hyperdjango.orgs.api_keys — organization-owned API keys.

Proves against a real database:
  1. One member holds a same-named key in two organizations; a duplicate name
     inside one organization is refused by the partial unique index
  2. verify() returns the right instance, and rejects revoked / expired keys
  3. A forged key is rejected with ZERO database queries (HMAC pre-check)
  4. revoke_for_member() deactivates only that member's keys in that org
  5. touch_last_used() writes at most once per minute
  6. OrgAPIKeyAuth sets request.api_principal with scopes and org roles,
     passes a keyless request through, 401s an invalid key, 403s an
     inactive organization, and never establishes a tenant context
  7. api_principal is present on BOTH Request construction paths (the native
     server's Request(...) and Request.from_asgi()) and defaults to None
  8. The verified-key cache: a repeat call costs zero queries, a forgery is
     neither queried nor cached, revocation and organization deactivation are
     refused on the very next request, an expired key is refused from cache,
     the TTL re-verifies, and concurrent worker threads agree

Run: uv run hyper-test orgs_api_keys
"""

import asyncio
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

from hyperdjango.tenantref import TenantKey
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

TABLE = "oak_test_keys"


async def _fails(coro) -> Exception | None:
    """Await ``coro`` and return the exception it raised, or None."""
    try:
        await coro
    except Exception as exc:
        return exc
    return None


async def _echo(request):
    """Terminal middleware link: hands back the request it was given."""
    return request


async def main() -> bool:
    from hyperdjango.auth.permissions import PermissionChecker
    from hyperdjango.auth.user import (
        User,
        drop_rbac_tables,
        ensure_rbac_tables,
    )
    from hyperdjango.conf import get_setting
    from hyperdjango.database import Database, set_db
    from hyperdjango.exceptions import HTTPException
    from hyperdjango.mixins import TimestampMixin
    from hyperdjango.models import Field, create_table_for_model
    from hyperdjango.orgs.api_keys import OrgAPIKeyAuth, OrgAPIKeyMixin
    from hyperdjango.orgs.models import (
        DEACTIVATED,
        LIFECYCLE,
        Membership,
        Organization,
        drop_org_tables,
        ensure_org_tables,
    )
    from hyperdjango.orgs.principal import OrgPrincipal
    from hyperdjango.request import Request
    from hyperdjango.signing import SigningKey
    from hyperdjango.tenancy import get_tenant
    from hyperdjango.ttlcache import TTLCache

    class CountingDatabase(Database):
        """Database that counts every statement, to prove a forgery never queries."""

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

    class OrgKey(OrgAPIKeyMixin, TimestampMixin):
        """Concrete organization key model under test."""

        class Meta:
            table = TABLE

        class TokenConfig:
            keys = [SigningKey(secret="org-api-key-test-secret-0123456789", version=1)]
            key_display_prefix = "sk_oak_"

        id: int = Field(primary_key=True, auto=True)

    db = CountingDatabase(DB_URL, max_size=3)
    await db.connect()
    set_db(db)

    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(OrgKey, db=db)

        checker = PermissionChecker(db)
        member = await User.objects.create(
            username="member", email="member@example.com", password_hash="x"
        )
        other = await User.objects.create(
            username="other", email="other@example.com", password_hash="x"
        )
        # authority-write: fixture organizations; this file tests the key middleware, not how one is created
        org_a = await Organization.objects.create(slug="org-a", name="Org A")
        # authority-write: a fixture organization; this file tests the key middleware, not how one is created
        org_b = await Organization.objects.create(slug="org-b", name="Org B")
        # A key acts as its creator, and only while the creator is an ACTIVE
        # member: without a membership row the key is refused.
        for org in (org_a, org_b):
            # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
            await Membership.objects.create(user_id=member.id, org_id=org.id)

        print("\n── Uniqueness: one name per (org, creator) ──")
        res_a = await OrgKey.generate(
            org_id=org_a.id,
            created_by_user_id=member.id,
            name="ci",
            scopes="read,write",
        )
        res_b = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=member.id, name="ci", scopes="read"
        )
        check(
            "same name allowed in a second organization", res_b.instance.id is not None
        )
        dup = await _fails(
            OrgKey.generate(
                org_id=org_a.id, created_by_user_id=member.id, name="ci", scopes="read"
            )
        )
        check(
            "duplicate name in the same organization refused",
            dup is not None,
            repr(dup),
        )
        # A different member may reuse the name inside the same organization.
        res_other = await OrgKey.generate(
            org_id=org_a.id, created_by_user_id=other.id, name="ci", scopes="read"
        )
        check("another member may reuse the name", res_other.instance.id is not None)
        # An organization-owned key (no creator) is unique per (org, name).
        await OrgKey.generate(org_id=org_a.id, created_by_user_id=None, name="svc")
        dup_svc = await _fails(
            OrgKey.generate(org_id=org_a.id, created_by_user_id=None, name="svc")
        )
        check(
            "duplicate creator-less name refused (NULL is not an exemption)",
            dup_svc is not None,
            repr(dup_svc),
        )

        print("\n── verify() ──")
        found = await OrgKey.verify(res_a.raw_key)
        check(
            "verify returns the matching instance",
            found is not None and found.id == res_a.instance.id,
        )
        check(
            "verify carries the organization",
            found is not None and found.org_id == org_a.id,
        )
        check(
            "the org-B key resolves to org B",
            (await OrgKey.verify(res_b.raw_key)).org_id == org_b.id,
        )

        revoked = await OrgKey.generate(
            org_id=org_a.id, created_by_user_id=member.id, name="revoked"
        )
        await OrgKey.objects.filter(id=revoked.instance.id).update(is_active=False)
        check("revoked key rejected", await OrgKey.verify(revoked.raw_key) is None)

        expired = await OrgKey.generate(
            org_id=org_a.id,
            created_by_user_id=member.id,
            name="expired",
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
        check("expired key rejected", await OrgKey.verify(expired.raw_key) is None)

        print("\n── Forgery is rejected before any database hit ──")
        forged = "sk_oak_" + "A" * 48
        check(
            "forged key fails the signature pre-check",
            not OrgKey.verify_signature_only(forged),
        )
        CountingDatabase.queries = 0
        check("forged key rejected by verify()", await OrgKey.verify(forged) is None)
        check(
            "forged key cost zero queries",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        # A key with the wrong display prefix is rejected just as cheaply.
        CountingDatabase.queries = 0
        check(
            "wrong-prefix key rejected",
            await OrgKey.verify("nope_" + res_a.raw_key) is None,
        )
        check("wrong-prefix key cost zero queries", CountingDatabase.queries == 0)

        print("\n── revoke_for_member ──")
        n = await OrgKey.revoke_for_member(org_a.id, member.id, db=db)
        check("revoked the member's live keys in org A", n >= 1, f"n={n}")
        check(
            "the member's org-A key no longer verifies",
            await OrgKey.verify(res_a.raw_key) is None,
        )
        check(
            "the member's org-B key still verifies",
            await OrgKey.verify(res_b.raw_key) is not None,
        )
        check(
            "another member's org-A key is untouched",
            await OrgKey.verify(res_other.raw_key) is not None,
        )
        check(
            "revoking again is a no-op",
            await OrgKey.revoke_for_member(org_a.id, member.id, db=db) == 0,
        )

        print("\n── touch_last_used throttling ──")
        live = await OrgKey.verify(res_b.raw_key)
        check("first touch writes", await OrgKey.touch_last_used(live, db=db))
        check(
            "immediate second touch is skipped",
            not await OrgKey.touch_last_used(live, db=db),
        )
        stored = await OrgKey.objects.filter(id=live.id).first()
        check("last_used_at persisted", stored.last_used_at is not None)
        await OrgKey.objects.filter(id=live.id).update(
            last_used_at=datetime.now(UTC) - timedelta(minutes=2)
        )
        stale = await OrgKey.objects.filter(id=live.id).first()
        check(
            "touch writes again once the interval has passed",
            await OrgKey.touch_last_used(stale, db=db),
        )

        print("\n── OrgAPIKeyAuth middleware ──")
        role = await checker.ensure_group("org-admin", tenant=TenantKey.org(org_b.id))
        await checker.grant_role(member.id, role, tenant=TenantKey.org(org_b.id))
        auth = OrgAPIKeyAuth(model=OrgKey, db=db)

        keyless = Request(method="GET", path="/")
        out = await auth(keyless, _echo)
        check("a keyless request passes through", out is keyless)
        check("a keyless request has no principal", keyless.api_principal is None)

        bearer = Request(
            method="GET", path="/", headers={"authorization": f"Bearer {res_b.raw_key}"}
        )
        await auth(bearer, _echo)
        principal = bearer.api_principal
        check("principal set from a Bearer key", isinstance(principal, OrgPrincipal))
        check("principal carries the key's organization", principal.org_id == org_b.id)
        check("principal carries the creating user", principal.user_id == member.id)
        check(
            "principal parses the key's scopes", principal.scopes == frozenset({"read"})
        )
        check("principal records how it was established", principal.via == "api_key")
        check(
            "principal carries the user's roles in that org",
            "org-admin" in principal.org_roles,
        )
        check("the middleware sets no tenant context", get_tenant() is None)

        alt = Request(method="GET", path="/", headers={"x-api-key": res_b.raw_key})
        await auth(alt, _echo)
        check("X-API-Key is accepted too", alt.api_principal is not None)
        check("X-API-Key principal matches", alt.api_principal.org_id == org_b.id)

        # A non-Bearer Authorization header is not misread as a key.
        basic = Request(method="GET", path="/", headers={"authorization": "Basic abc"})
        out_basic = await auth(basic, _echo)
        check("a non-Bearer Authorization header passes through", out_basic is basic)
        check(
            "a non-Bearer Authorization header sets no principal",
            basic.api_principal is None,
        )

        bad = Request(
            method="GET", path="/", headers={"authorization": f"Bearer {forged}"}
        )
        err = await _fails(auth(bad, _echo))
        check("a forged key raises", isinstance(err, HTTPException))
        check(
            "a forged key is a 401",
            isinstance(err, HTTPException) and err.status_code == 401,
        )

        rev = Request(
            method="GET", path="/", headers={"authorization": f"Bearer {res_a.raw_key}"}
        )
        err_rev = await _fails(auth(rev, _echo))
        check(
            "a revoked key is a 401",
            isinstance(err_rev, HTTPException) and err_rev.status_code == 401,
        )

        print("\n── Inactive organization ──")
        # authority-write: the lifecycle event is written directly so the key middleware is tested against an out-of-service organization on its own
        await org_b.set_status(LIFECYCLE, DEACTIVATED, reason="fixture", db=db)
        # A timeline write outside the service is not a path the middleware can observe; OrgService
        # calls invalidate() for exactly this reason, so the test does too.
        OrgAPIKeyAuth.invalidate(org_id=org_b.id)
        inactive = Request(
            method="GET", path="/", headers={"authorization": f"Bearer {res_b.raw_key}"}
        )
        err_org = await _fails(auth(inactive, _echo))
        check(
            "an inactive organization is a 403",
            isinstance(err_org, HTTPException) and err_org.status_code == 403,
        )
        check(
            "no principal is set for an inactive organization",
            inactive.api_principal is None,
        )
        # authority-write: the lifecycle event is written directly so the key middleware is tested against an out-of-service organization on its own
        await org_b.clear_status(LIFECYCLE, reason="fixture", db=db)
        OrgAPIKeyAuth.invalidate(org_id=org_b.id)

        print("\n── Request attribute parity (native and ASGI paths) ──")
        # The native server constructs Request(...) directly (see the HyperApp
        # dispatch boundary); the ASGI path goes through from_asgi().
        native_req = Request(
            method="GET", path="/", headers={"x-forwarded-for": "1.2.3.4"}
        )
        asgi_req = Request.from_asgi(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"x-api-key", b"k")],
                "query_string": b"",
            }
        )
        check(
            "native-path Request exposes api_principal",
            native_req.api_principal is None,
        )
        check("ASGI-path Request exposes api_principal", asgi_req.api_principal is None)
        check(
            "api_principal is a declared field, not a stray attribute",
            "api_principal" in Request.__dataclass_fields__,
        )
        check("existing api_key attribute untouched", native_req.api_key is None)
        check(
            "existing api_key_valid attribute untouched",
            native_req.api_key_valid is False,
        )

        # The same middleware populates a Request built the ASGI way.
        asgi_auth_req = Request.from_asgi(
            {
                "type": "http",
                "method": "GET",
                "path": "/",
                "headers": [(b"authorization", f"Bearer {res_b.raw_key}".encode())],
                "query_string": b"",
            }
        )
        await auth(asgi_auth_req, _echo)
        check(
            "the middleware populates an ASGI-constructed Request",
            asgi_auth_req.api_principal is not None
            and asgi_auth_req.api_principal.org_id == org_b.id,
        )

        print("\n── Verified-key cache ──")

        def _bearer(raw_key: str) -> Request:
            return Request(
                method="GET", path="/", headers={"authorization": f"Bearer {raw_key}"}
            )

        cached_key = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=member.id, name="cached"
        )
        # A fake clock makes TTL expiry a decision the test makes rather than a
        # real delay it waits out — the same reason TTLCache accepts one.
        now = [1_000.0]
        cache_auth = OrgAPIKeyAuth(model=OrgKey, db=db, clock=lambda: now[0])

        check(
            "the cache TTL comes from ORG_API_KEY_CACHE_TTL_SECONDS",
            cache_auth.cache_ttl_seconds
            == float(get_setting("ORG_API_KEY_CACHE_TTL_SECONDS")),
            f"cache_ttl_seconds={cache_auth.cache_ttl_seconds}",
        )

        first = _bearer(cached_key.raw_key)
        CountingDatabase.queries = 0
        await cache_auth(first, _echo)
        warm = CountingDatabase.queries
        check("the first call verifies against the database", warm > 0, f"n={warm}")
        check("the first call sets a principal", first.api_principal is not None)

        CountingDatabase.queries = 0
        repeat = _bearer(cached_key.raw_key)
        await cache_auth(repeat, _echo)
        check(
            "a repeat call costs zero queries",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        check(
            "the cached principal matches the verified one",
            repeat.api_principal.org_id == first.api_principal.org_id
            and repeat.api_principal.user_id == first.api_principal.user_id
            and repeat.api_principal.scopes == first.api_principal.scopes,
        )
        check(
            "a cache hit does not re-touch last_used_at",
            CountingDatabase.queries == 0,
        )

        CountingDatabase.queries = 0
        forged_req = _bearer(forged)
        err_forged = await _fails(cache_auth(forged_req, _echo))
        check(
            "a forged key is still a 401",
            isinstance(err_forged, HTTPException) and err_forged.status_code == 401,
        )
        check(
            "a forged key costs zero queries through the cache path",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        check(
            "a forged key leaves nothing in the cache",
            len(cache_auth._verified._entries) == 1,
            f"entries={len(cache_auth._verified._entries)}",
        )

        # A well-signed key for a hash no row matches must not be cached either:
        # the next request has to reach the database, or issuing a key would be
        # delayed by a TTL.
        unknown = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=member.id, name="unknown"
        )
        await OrgKey.objects.filter(id=unknown.instance.id).delete()
        err_unknown = await _fails(cache_auth(_bearer(unknown.raw_key), _echo))
        check(
            "an unknown key is a 401",
            isinstance(err_unknown, HTTPException) and err_unknown.status_code == 401,
        )
        CountingDatabase.queries = 0
        await _fails(cache_auth(_bearer(unknown.raw_key), _echo))
        check(
            "an unknown key is re-verified rather than cached as a refusal",
            CountingDatabase.queries > 0,
            f"queries={CountingDatabase.queries}",
        )

        print("\n── Revocation beats the cache ──")
        warm_req = _bearer(cached_key.raw_key)
        await cache_auth(warm_req, _echo)
        check("the key is warm again", warm_req.api_principal is not None)
        check(
            "deactivate() reports the revocation",
            await OrgKey.deactivate(cached_key.instance.id, db=db),
        )
        CountingDatabase.queries = 0
        err_revoked = await _fails(cache_auth(_bearer(cached_key.raw_key), _echo))
        check(
            "a revoked key is refused on the very next request",
            isinstance(err_revoked, HTTPException) and err_revoked.status_code == 401,
            repr(err_revoked),
        )
        check(
            "the refusal came from a fresh lookup, not the cache",
            CountingDatabase.queries > 0,
        )

        member_key = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=member.id, name="member-cached"
        )
        await cache_auth(_bearer(member_key.raw_key), _echo)
        await OrgKey.revoke_for_member(org_b.id, member.id, db=db)
        err_member = await _fails(cache_auth(_bearer(member_key.raw_key), _echo))
        check(
            "revoke_for_member drops the cached verification too",
            isinstance(err_member, HTTPException) and err_member.status_code == 401,
            repr(err_member),
        )

        print("\n── Expiry is re-checked on every cache hit ──")
        expiring = await OrgKey.generate(
            org_id=org_b.id,
            created_by_user_id=None,
            name="expiring",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        live_req = _bearer(expiring.raw_key)
        await cache_auth(live_req, _echo)
        check("an unexpired key is accepted", live_req.api_principal is not None)
        # Walk the entry's expiry into the past rather than waiting out a real
        # one: what is under test is that the check reads the CACHED expiry on
        # every request, not how long the clock takes to get there.
        expiring_hash = OrgKey.reference_hash(expiring.raw_key)
        cached_entry = cache_auth._verified._entries[expiring_hash].value
        check(
            "the cache carries the key's expiry",
            cached_entry.expires_at is not None,
        )
        cached_entry.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        # A hit on this thread is answered from its own copy of the entry, so a
        # hand edit of the shared entry reaches the next request once that copy
        # is gone; emptying the fronts is what every invalidation does first.
        cache_auth._clear_fronts()
        CountingDatabase.queries = 0
        err_exp = await _fails(cache_auth(_bearer(expiring.raw_key), _echo))
        check(
            "an expired key is refused from the cache entry",
            isinstance(err_exp, HTTPException) and err_exp.status_code == 401,
            repr(err_exp),
        )
        check(
            "the expiry refusal costs no query",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )

        print("\n── TTL expiry re-verifies ──")
        ttl_key = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=None, name="ttl"
        )
        await cache_auth(_bearer(ttl_key.raw_key), _echo)
        CountingDatabase.queries = 0
        await cache_auth(_bearer(ttl_key.raw_key), _echo)
        check(
            "inside the TTL the entry is reused",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        now[0] += cache_auth.cache_ttl_seconds + 1.0
        CountingDatabase.queries = 0
        after_ttl = _bearer(ttl_key.raw_key)
        await cache_auth(after_ttl, _echo)
        check(
            "past the TTL the key is verified again",
            CountingDatabase.queries > 0,
            f"queries={CountingDatabase.queries}",
        )
        check(
            "the re-verified key still authorizes", after_ttl.api_principal is not None
        )

        print("\n── Deactivated organization is refused immediately ──")
        org_key = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=None, name="org-active"
        )
        await cache_auth(_bearer(org_key.raw_key), _echo)
        # authority-write: the lifecycle event is written directly so the key middleware is tested against an out-of-service organization on its own
        await org_b.set_status(LIFECYCLE, DEACTIVATED, reason="fixture", db=db)
        OrgAPIKeyAuth.invalidate(org_id=org_b.id)
        err_dead = await _fails(cache_auth(_bearer(org_key.raw_key), _echo))
        check(
            "a key for a deactivated organization is a 403 on the next request",
            isinstance(err_dead, HTTPException) and err_dead.status_code == 403,
            repr(err_dead),
        )
        # authority-write: the lifecycle event is written directly so the key middleware is tested against an out-of-service organization on its own
        await org_b.clear_status(LIFECYCLE, reason="fixture", db=db)
        OrgAPIKeyAuth.invalidate(org_id=org_b.id)
        back = _bearer(org_key.raw_key)
        await cache_auth(back, _echo)
        check("reactivating restores the key at once", back.api_principal is not None)

        print("\n── Concurrent workers share one cache ──")
        # The cache is read and written by every worker thread of a
        # free-threaded server, so it is exercised from several threads at once
        # — each with its own event loop, as a worker has — against one map.
        builds = [0]
        build_lock = threading.Lock()
        shared: TTLCache[str, int] = TTLCache(ttl=30.0)

        async def build_one() -> int:
            with build_lock:
                builds[0] += 1
            await asyncio.sleep(0.01)
            return 42

        def worker() -> list[int]:
            async def run() -> list[int]:
                return list(
                    await asyncio.gather(
                        *(shared.get("k", build_one) for _ in range(16))
                    )
                )

            return asyncio.run(run())

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = [
                r for chunk in pool.map(lambda _: worker(), range(4)) for r in chunk
            ]
        check(
            "every worker thread reads the same value",
            len(results) == 64 and set(results) == {42},
            f"results={sorted(set(results))} n={len(results)}",
        )
        check(
            "concurrent misses converge on one entry",
            len(shared._entries) == 1 and builds[0] <= 64,
            f"entries={len(shared._entries)} builds={builds[0]}",
        )

        # The same key verified concurrently through the middleware yields one
        # consistent principal, with at most one verification round trip after
        # the first request warms the entry.
        conc_key = await OrgKey.generate(
            org_id=org_b.id, created_by_user_id=None, name="concurrent"
        )
        await cache_auth(_bearer(conc_key.raw_key), _echo)
        conc_reqs = [_bearer(conc_key.raw_key) for _ in range(12)]
        CountingDatabase.queries = 0
        await asyncio.gather(*(cache_auth(r, _echo) for r in conc_reqs))
        check(
            "concurrent cached requests cost zero queries",
            CountingDatabase.queries == 0,
            f"queries={CountingDatabase.queries}",
        )
        check(
            "concurrent cached requests agree on the organization",
            {r.api_principal.org_id for r in conc_reqs} == {org_b.id},
        )

        print(f"\n{'=' * 50}")
        return finish()
    finally:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await db.disconnect()


def _main() -> bool:
    return asyncio.run(main())


if __name__ == "__main__":
    run_main(_main)
