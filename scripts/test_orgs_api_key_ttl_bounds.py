# hyper-test: db_isolated
"""``ORG_API_KEY_CACHE_TTL_SECONDS`` has a range, and its safest value works.

What was wrong
--------------
``ORG_API_KEY_CACHE_TTL_SECONDS`` is the length of the window in which an organization
API key revoked by ANOTHER process keeps authenticating here. It carried no
``min_value`` and no ``max_value``, so ``86400`` was accepted in silence: a
twenty-four hour revocation window on a multi-worker deployment, with nothing
anywhere saying so.

And ``0`` — the obvious thing an operator types to take the cache out of the
picture and make every revocation immediate — did not disable anything. It
reached ``TTLCache.__init__`` and raised ``ValueError: ttl must be > 0, got
0.0`` from a module three levels down that named neither the setting, nor
``install_organizations``, nor what to set instead. The application did not
start, and the traceback pointed at a cache the operator had never heard of.
Every other ``ORG_*`` setting refuses a bad value by naming the fix; this was
the one that did not.

What this proves
----------------
* ``ORG_API_KEY_CACHE_TTL_SECONDS=0`` builds a middleware that caches nothing: a second
  request with the same key re-reads the row, and a key revoked by a write this
  process's cache never saw is refused on the very next call.
* A SETTING value above the maximum is refused when the middleware is built, by
  a message naming the setting, the value and the legal range — not by a cache
  internal. The maximum is on the setting because the setting is what a
  deployment turns.
* An explicit ``OrgAPIKeyAuth(cache_ttl_seconds=...)`` is held only to "is this a
  lifetime": a negative one is refused naming the argument, and a long one is a
  decision made in code and stands.
* A legal non-zero TTL still caches: the second request asks no question. That
  is the check that keeps this from passing by simply breaking the cache.
* The setting's declared bounds and the bounds the middleware enforces are the
  same object, so they cannot drift.

Run: uv run hyper-test orgs_api_key_ttl_bounds
"""

import asyncio
from unittest.mock import patch

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.conf import DEFAULTS, SETTING_DEFINITIONS, clear_settings_cache
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, create_table_for_model
from hyperdjango.orgs.api_keys import (
    _CACHE_TTL_MAX,
    _CACHE_TTL_MIN,
    OrgAPIKeyAuth,
    OrgAPIKeyMixin,
    _DisabledCache,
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

TABLE = "oaktb_test_keys"
SETTING = "ORG_API_KEY_CACHE_TTL_SECONDS"


class BoundsKey(OrgAPIKeyMixin, TimestampMixin):
    """The application's concrete key model."""

    class Meta:
        table = TABLE

    class TokenConfig:
        keys = [SigningKey(secret="orgs-api-key-bounds-secret-0123456789", version=1)]
        key_display_prefix = "sk_oaktb_"

    id: int = Field(primary_key=True, auto=True)


class CountingDatabase(Database):
    """Counts statements, so "this request asked nothing" is a measurement."""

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
    return request


def _request(raw_key: str) -> Request:
    return Request(method="GET", path="/machine", headers={"x-api-key": raw_key})


async def _status(mw: OrgAPIKeyAuth, raw_key: str) -> int:
    try:
        await mw(_request(raw_key), _echo)
    except HTTPException as exc:
        return exc.status_code
    return 200


def _build(ttl: object) -> tuple[OrgAPIKeyAuth | None, BaseException | None]:
    """Build a middleware with ``ORG_API_KEY_CACHE_TTL_SECONDS`` set to ``ttl``."""
    with patch.dict(DEFAULTS, {SETTING: ttl}, clear=False):
        clear_settings_cache()
        try:
            return OrgAPIKeyAuth(model=BoundsKey), None
        except ValueError as exc:
            return None, exc
        finally:
            clear_settings_cache()


def test_setting_declares_the_range() -> None:
    definition = SETTING_DEFINITIONS[SETTING]
    check(
        "the setting declares a minimum of 0, so disabling the cache is legal",
        definition.min_value == 0,
        repr(definition.min_value),
    )
    check(
        "the setting declares a maximum, so the revocation window is bounded",
        definition.max_value is not None and 0 < definition.max_value <= 3600,
        repr(definition.max_value),
    )
    check(
        "the middleware enforces the bounds the setting declares",
        (float(definition.min_value), float(definition.max_value))
        == (_CACHE_TTL_MIN, _CACHE_TTL_MAX),
        f"{_CACHE_TTL_MIN} {_CACHE_TTL_MAX} vs {definition.min_value} "
        f"{definition.max_value}",
    )
    check(
        "the description tells an operator what 0 means",
        "0 disables the cache" in definition.description,
        definition.description,
    )


def test_out_of_range_is_refused_by_name() -> None:
    mw, refusal = _build(int(_CACHE_TTL_MAX) + 1)
    check(
        "a TTL above the maximum is refused at construction",
        mw is None and isinstance(refusal, ValueError),
        f"built={mw is not None} {refusal}",
    )
    message = str(refusal)
    check("the refusal names the setting", SETTING in message, message)
    check(
        "the refusal names the legal range",
        f"{_CACHE_TTL_MAX:g}" in message and "range" in message,
        message,
    )
    check(
        "the refusal says what the number actually is",
        "revoked by ANOTHER process" in message,
        message,
    )

    mw, refusal = _build(-1)
    check(
        "a negative TTL is refused too",
        mw is None and isinstance(refusal, ValueError),
        f"built={mw is not None} {refusal}",
    )

    explicit = None
    try:
        OrgAPIKeyAuth(model=BoundsKey, cache_ttl_seconds=-5)
    except ValueError as exc:
        explicit = exc
    check(
        "an explicit cache_ttl_seconds= that is not a lifetime is refused, by argument name",
        isinstance(explicit, ValueError) and "cache_ttl_seconds" in str(explicit),
        str(explicit),
    )

    # The maximum is on the SETTING, not on the argument: it exists so a
    # deployment cannot widen the cross-process revocation window by typing a
    # bigger number into an environment variable. Code that constructs the
    # middleware directly can see the class it is configuring and is trusted
    # with a long-lived cache — a single-process tool, or a test that wants a
    # TTL nothing can expire out of underneath it.
    long_lived = OrgAPIKeyAuth(model=BoundsKey, cache_ttl_seconds=_CACHE_TTL_MAX + 300)
    check(
        "an explicit long cache_ttl_seconds= is a deliberate in-code choice and stands",
        long_lived.cache_ttl_seconds == _CACHE_TTL_MAX + 300,
        str(long_lived.cache_ttl_seconds),
    )
    long_lived.close()


async def test_zero_disables_the_cache(org_id: int, user_id: int) -> None:
    """Zero means no cache: every request re-reads, so revocation is immediate."""
    issued = await BoundsKey.generate(
        org_id=org_id, created_by_user_id=user_id, name="zero-ttl"
    )
    mw, refusal = _build(0)
    check(
        "ORG_API_KEY_CACHE_TTL_SECONDS=0 builds a middleware instead of raising",
        mw is not None,
        str(refusal),
    )
    if mw is None:
        return
    check(
        "the verified-key map is the no-cache stand-in",
        isinstance(mw._verified, _DisabledCache),
        type(mw._verified).__name__,
    )

    CountingDatabase.queries = 0
    check("the first call authenticates", await _status(mw, issued.raw_key) == 200)
    first = CountingDatabase.queries
    CountingDatabase.queries = 0
    check("the second call authenticates", await _status(mw, issued.raw_key) == 200)
    second = CountingDatabase.queries
    # Not "as many as the first": the role cache and the throttled last_used_at
    # write have their own lifetimes, so the second call is legitimately
    # cheaper. What matters is that it still READ THE KEY, which is what the
    # control below — zero queries at a non-zero TTL — makes an exact contrast.
    check(
        "the repeat call still asks the database — nothing was cached",
        first > 0 and second > 0,
        f"first={first} second={second}",
    )

    # Revoke by a write this middleware's caches never observe, which is what a
    # revocation made by another worker process looks like from in here.
    await BoundsKey.objects.filter(id=issued.instance.id).update(is_active=False)
    check(
        "a key revoked without any cache drop is refused on the next call",
        await _status(mw, issued.raw_key) == 401,
        "the cache is not actually disabled, so the revoked key still works",
    )
    mw.close()


async def test_a_legal_ttl_still_caches(org_id: int, user_id: int) -> None:
    """The control: the cache is still a cache at a non-zero TTL."""
    issued = await BoundsKey.generate(
        org_id=org_id, created_by_user_id=user_id, name="live-ttl"
    )
    mw, refusal = _build(int(_CACHE_TTL_MAX))
    check("the maximum TTL is accepted", mw is not None, str(refusal))
    if mw is None:
        return

    check("the first call authenticates", await _status(mw, issued.raw_key) == 200)
    CountingDatabase.queries = 0
    check("the second call authenticates", await _status(mw, issued.raw_key) == 200)
    check(
        "the repeat call asks nothing — the cache is doing its job",
        CountingDatabase.queries == 0,
        f"{CountingDatabase.queries} queries",
    )
    mw.close()


async def run_tests() -> None:
    db = CountingDatabase(DB_URL, max_size=3)
    await db.connect()
    set_db(db)
    try:
        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
        await drop_org_tables(db)
        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)
        await ensure_org_tables(db)
        await create_table_for_model(BoundsKey, db=db)

        member = await User.objects.create(
            username="machine", email="machine@example.test", password_hash="x"
        )
        # authority-write: a fixture organization; this file tests the key TTL bounds, not how one is created
        org = await Organization.objects.create(slug="acme", name="Acme")
        # A key acts as its creator, and only while the creator is an ACTIVE
        # member: without a membership row the key is refused.
        # authority-write: fixture seeding the key creator's active membership; key verification needs a live creator and the test is not about membership writes
        await Membership.objects.create(user_id=member.id, org_id=org.id)
        checker = PermissionChecker(db)
        role = await checker.ensure_group("svc", tenant=TenantKey.org(org.id))
        await checker.grant_role(member.id, role, tenant=TenantKey.org(org.id))

        print("\n── the setting declares its range ──")
        test_setting_declares_the_range()

        print("\n── and a value outside it is refused by name ──")
        test_out_of_range_is_refused_by_name()

        print("\n── zero disables the cache, and revocation is immediate ──")
        await test_zero_disables_the_cache(org.id, member.id)

        print("\n── while a legal TTL still caches ──")
        await test_a_legal_ttl_still_caches(org.id, member.id)

        await db.execute(f"DROP TABLE IF EXISTS {TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
