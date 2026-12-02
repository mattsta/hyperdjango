"""Round-trip audit, DB-backed carrier family: a value handed to a store comes back as itself.

# hyper-test: db_isolated

Run: uv run hyper-test roundtrip_carriers

What this holds
---------------
A carrier is a platform component that takes a caller's value, keeps it in
PostgreSQL, and hands it back later. Each is audited over the shared corpus
(``hyperdjango.testkit.roundtrip``): every value comes back the same type and
the same value, or is refused by name before anything is stored.

* ``DatabaseCache`` — ``set`` → ``get``, and ``get_or_set`` through its
  ``default_func`` (the miss answer and the next call's hit answer must agree).
* ``TwoTierCache(LocMemCache, DatabaseCache)`` — ``aset`` → ``aget`` answered
  by L1, and again after the L1 entry is evicted so L2 answers. The two paths
  must agree: a value L2 cannot hold is refused before L1 is written, so L1
  never answers a value L2 would not give back.
* ``DatabaseSessionStore`` — ``create`` → ``get`` of ``{"v": value}``.
* fixtures — a row saved through the ORM, ``dumpdata`` → table emptied →
  ``loaddata`` → read back, one field per column kind.

The task queue is not a carrier: ``hyperdjango.tasks`` keeps a task's
arguments in process memory and never writes them anywhere.

What was wrong
--------------
The three JSON carriers wrote with the RESPONSE writer (``fast_json_dumps``),
which widens a value JSON has no type for — a Decimal or a UUID to its text, a
datetime to ISO text, an enum member to its value, a tuple to an array — while
the jsonb column hands back JSON's own types. So ``DatabaseCache`` answered a
str for a Decimal it was given, a TwoTierCache answered the Decimal from L1
and the str from L2 for the same key, and a NaN reached PostgreSQL to be
refused there as ``invalid input syntax for type json``, naming nothing. Every
JSON store now writes through the bind writer, which takes JSON's own values
only and refuses anything else naming the value and where it sits. The
explicit checks at the end hold the mechanism itself: the refusal is raised
before a row exists, a TwoTierCache refusal leaves L1 untouched even with
``fail_silently``, and ``@cached`` over a DatabaseCache refuses a Decimal
result rather than cache its text.

Peak RSS: under 150 MB — one pool of four connections; the largest value is
64 KiB.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import decimal
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from hyperdjango.auth.db_sessions import DatabaseSessionStore, ensure_session_tables
from hyperdjango.cache import LocMemCache, cached
from hyperdjango.cache_adapters import TwoTierCache
from hyperdjango.database import Database, set_db
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.fixtures import dumpdata, loaddata
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query_cache_versions import DatabaseCacheEntry
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.roundtrip import (
    CORPUS,
    Codec,
    Kind,
    Sample,
    Value,
    difference,
    jsonb_value_space,
    run_audit,
)
from hyperdjango.testkit.tablereset import reset_tables
from hyperdjango.validation.core import ValidationErrors

DB_URL = isolated_database_url()

#: The kinds a JSON store carries: JSON's own values, each exactly itself.
_JSON_KINDS = frozenset(
    {
        Kind.NONE,
        Kind.BOOL,
        Kind.INT,
        Kind.INT64,
        Kind.BIGINT,
        Kind.FLOAT,
        Kind.STR,
        Kind.STR_CONTROL,
        Kind.STR_LARGE,
        Kind.LIST,
        Kind.DICT,
    }
)

#: A str holding U+0000 is a JSON value that jsonb cannot store; PostgreSQL
#: refuses it by name ("unsupported Unicode escape sequence"). It is held apart
#: from the audit so the audit's refusals can be the platform's own — which is
#: what shows a NaN refused here rather than by the server.
_AUDITED = frozenset(Kind) - {Kind.STR_NUL}

#: The platform's named refusals. DatabaseError is deliberately absent from
#: the JSON carriers' list: a value reaching PostgreSQL to be refused there is
#: the defect this family was written against.
_REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    UnicodeError,
)


@dataclass(slots=True)
class _Harness:
    loop: asyncio.AbstractEventLoop
    db: Database

    def run[T](self, coro: Awaitable[T]) -> T:
        return self.loop.run_until_complete(coro)


def _sync(
    h: _Harness, trip: Callable[[Sample], Awaitable[Value]]
) -> Callable[[Sample], Value]:
    def run(sample: Sample) -> Value:
        return h.run(trip(sample))

    return run


def _in_jsonb(run: Callable[[Sample], Value]) -> Callable[[Sample], Value]:
    """A store backed by a jsonb column answers inside jsonb's value space —
    the decided semantics for numbers in jsonb (numeric has no negative zero
    and prints an exponent-form integral float as digits). A value equal to
    that is the value itself; anything else is a change."""

    def trip(sample: Sample) -> Value:
        got = run(sample)
        return (
            sample.value
            if difference(jsonb_value_space(sample.value), got) is None
            else got
        )

    return trip


_MISSING = "<missing>"
_KEY = "rt-carrier"


# ── DatabaseCache ───────────────────────────────────────────────────────────


def _cache_set_get(h: _Harness, cache: DatabaseCache) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        await cache.delete(_KEY)
        await cache.set(_KEY, sample.value)
        return await cache.get(_KEY, default=_MISSING)

    return _sync(h, trip)


def _cache_get_or_set(h: _Harness, cache: DatabaseCache) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        await cache.delete(_KEY)
        miss = await cache.get_or_set(_KEY, lambda: sample.value)
        hit = await cache.get_or_set(_KEY, lambda: _MISSING)
        gap = difference(miss, hit)
        if gap is not None:
            raise AssertionError(f"the miss answered one value, the hit another: {gap}")
        return hit

    return _sync(h, trip)


# ── TwoTierCache ────────────────────────────────────────────────────────────


def _two_tier(
    h: _Harness, tier: TwoTierCache, evict_l1: bool
) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        tier.l1.delete(_KEY)
        await tier.l2.delete(_KEY)
        await tier.aset(_KEY, sample.value)
        if evict_l1:
            tier.l1.delete(_KEY)
        return await tier.aget(_KEY, default=_MISSING)

    return _sync(h, trip)


# ── DatabaseSessionStore ────────────────────────────────────────────────────


def _session(h: _Harness, store: DatabaseSessionStore) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        session_id = await store.create({"v": sample.value})
        data = await store.get(session_id)
        await store.delete(session_id)
        assert data is not None, "the session just created was not found"
        return data["v"]

    return _sync(h, trip)


# ── Fixtures: dumpdata → loaddata of one field per column kind ──────────────


class RtCarrierRow(TimestampMixin, Model):
    class Meta:
        table = "rt_carrier_row"

    id: int = Field(primary_key=True, auto=True)
    b: bool | None = Field(default=None)
    i: int | None = Field(default=None)
    n: decimal.Decimal | None = Field(default=None)
    f: float | None = Field(default=None)
    s: str | None = Field(default=None)
    by: bytes | None = Field(default=None)
    ts: dt.datetime | None = Field(default=None)
    d: dt.date | None = Field(default=None)
    t: dt.time | None = Field(default=None)
    td: dt.timedelta | None = Field(default=None)
    u: uuid.UUID | None = Field(default=None)
    j: dict | None = Field(default=None)


_FIXTURE_FIELD: dict[Kind, str] = {
    Kind.BOOL: "b",
    Kind.INT: "i",
    Kind.INT64: "i",
    Kind.BIGINT: "i",
    Kind.FLOAT: "f",
    Kind.NONFINITE: "f",
    Kind.STR: "s",
    Kind.STR_CONTROL: "s",
    Kind.STR_LARGE: "s",
    Kind.SURROGATE: "s",
    Kind.BYTES: "by",
    Kind.DECIMAL: "n",
    Kind.DECIMAL_SPECIAL: "n",
    Kind.DATETIME: "ts",
    Kind.DATETIME_AWARE: "ts",
    Kind.DATETIME_ZONED: "ts",
    Kind.DATE: "d",
    Kind.TIME: "t",
    Kind.TIME_AWARE: "t",
    Kind.TIMEDELTA: "td",
    Kind.UUID: "u",
    Kind.DICT: "j",
    Kind.DICT_NONSTR_KEY: "j",
}

# numeric holds up to 131072 digits before the point.
_WIDE = decimal.Context(prec=131072 + 16383)


def _fixture_expect(sample: Sample) -> Value:
    """What the row holds after the ORM wrote it: the column's value space
    (numeric has no negative zero or positive exponent, timestamptz reads back
    at UTC) and nothing else — the fixture must carry exactly that."""
    value = sample.value
    if isinstance(value, decimal.Decimal) and value.is_finite():
        if value.as_tuple().exponent > 0:
            value = value.quantize(decimal.Decimal(1), context=_WIDE)
        return value.copy_abs() if value.is_zero() else value
    if isinstance(value, dt.datetime) and value.tzinfo is not None:
        return value.astimezone(dt.UTC)
    return value


def _fixtures(h: _Harness) -> Callable[[Sample], Value]:
    async def trip(sample: Sample) -> Value:
        name = _FIXTURE_FIELD[sample.kind]
        await reset_tables(h.db, [RtCarrierRow])
        await RtCarrierRow(**{name: sample.value}).save()
        stored = (await RtCarrierRow.objects.get()).__dict__[name]
        dumped = await dumpdata([RtCarrierRow])
        await reset_tables(h.db, [RtCarrierRow])
        result = await loaddata(dumped, db=h.db)
        if result.errors:
            raise AssertionError(
                f"loaddata could not read what dumpdata wrote: {result.errors[0]}"
            )
        loaded = (await RtCarrierRow.objects.get()).__dict__[name]
        gap = difference(stored, loaded)
        if gap is not None:
            return loaded
        return (
            sample.value
            if difference(_fixture_expect(sample), stored) is None
            else stored
        )

    return _sync(h, trip)


# The ORM maps ``dt.time`` to ``time`` (no offset) and ``dt.datetime`` to
# ``timestamptz`` (an instant): an aware time and a naive datetime are refused
# at save, as are a lone surrogate, a non-finite float's JSON home and a
# non-str key. An int past 64 bits does not fit ``bigint``.
_FIXTURE_CARRIES = frozenset(_FIXTURE_FIELD) - {
    Kind.SURROGATE,
    Kind.DICT_NONSTR_KEY,
    Kind.INT64,
    Kind.BIGINT,
    Kind.TIME_AWARE,
    Kind.DATETIME,
    # A model str field refuses C0 controls by default, at loaddata as at save.
    Kind.STR_CONTROL,
}


# ── The audit ───────────────────────────────────────────────────────────────

_CACHE_SET = "DatabaseCache set → get"
_CACHE_GOS = "DatabaseCache get_or_set"
_TIER_L1 = "TwoTierCache aset → aget (L1 answers)"
_TIER_L2 = "TwoTierCache aset → aget (L1 evicted, L2 answers)"
_SESSION = "DatabaseSessionStore create → get"
_FIXTURES = "fixtures dumpdata → loaddata"


def _codecs(h: _Harness) -> tuple[Codec, ...]:
    cache = DatabaseCache(h.db, default_ttl=300)
    tier = TwoTierCache(LocMemCache(max_size=16), DatabaseCache(h.db, default_ttl=300))
    store = DatabaseSessionStore(max_age=300)
    return (
        Codec(
            name=_CACHE_SET,
            trip=_in_jsonb(_cache_set_get(h, cache)),
            carries=_JSON_KINDS,
            covers=(
                "hyperdjango/cache.py:DatabaseCache.set",
                "hyperdjango/cache.py:DatabaseCache.get",
            ),
            refusals=_REFUSALS,
            kinds=_AUDITED,
        ),
        Codec(
            name=_CACHE_GOS,
            trip=_in_jsonb(_cache_get_or_set(h, cache)),
            carries=_JSON_KINDS,
            covers=("hyperdjango/cache.py:DatabaseCache.get_or_set",),
            refusals=_REFUSALS,
            kinds=_AUDITED,
        ),
        Codec(
            name=_TIER_L1,
            trip=_two_tier(h, tier, evict_l1=False),
            carries=_JSON_KINDS,
            covers=("hyperdjango/cache_adapters.py:TwoTierCache.aset",),
            refusals=_REFUSALS,
            kinds=_AUDITED,
        ),
        Codec(
            name=_TIER_L2,
            trip=_in_jsonb(_two_tier(h, tier, evict_l1=True)),
            carries=_JSON_KINDS,
            covers=("hyperdjango/cache_adapters.py:TwoTierCache.aget",),
            refusals=_REFUSALS,
            kinds=_AUDITED,
        ),
        Codec(
            name=_SESSION,
            trip=_in_jsonb(_session(h, store)),
            carries=_JSON_KINDS,
            covers=(
                "hyperdjango/auth/db_sessions.py:DatabaseSessionStore.create",
                "hyperdjango/auth/db_sessions.py:DatabaseSessionStore.get",
            ),
            refusals=_REFUSALS,
            kinds=_AUDITED,
        ),
        Codec(
            name=_FIXTURES,
            trip=_fixtures(h),
            carries=_FIXTURE_CARRIES,
            covers=(
                "hyperdjango/fixtures.py:dumpdata",
                "hyperdjango/fixtures.py:loaddata",
            ),
            refusals=(*_REFUSALS, DatabaseError, ValidationErrors),
            kinds=frozenset(_FIXTURE_FIELD),
        ),
    )


KNOWN_OPEN: dict[tuple[str, Kind], str] = {}


# ── The mechanism, held explicitly ──────────────────────────────────────────


async def _row_count(db: Database, key_suffix: str) -> int:
    return await db.query_val(
        "SELECT count(*) FROM hyper_cache WHERE key LIKE $1", "%" + key_suffix
    )


async def _refusal(call: Awaitable[object]) -> str:
    try:
        await call
    except (TypeError, ValueError) as exc:
        return f"{type(exc).__name__}: {exc}"
    return ""


async def test_the_database_cache_refuses_before_a_row_exists(db: Database) -> None:
    cache = DatabaseCache(db, default_ttl=300)
    text = await _refusal(cache.set("rt-decimal", decimal.Decimal("1.50")))
    check(
        "DatabaseCache.set refuses a Decimal, naming it",
        "Decimal('1.50') (Decimal) is not a JSON value" in text,
        text or "accepted",
    )
    check("and wrote no row for it", await _row_count(db, "rt-decimal") == 0)

    text = await _refusal(cache.set("rt-nan", {"reading": float("nan")}))
    check(
        "DatabaseCache.set refuses a NaN by name and place, before PostgreSQL sees it",
        text.startswith("ValueError:") and "NaN" in text and "['reading']" in text,
        text or "accepted",
    )
    check("and wrote no row for it", await _row_count(db, "rt-nan") == 0)

    text = await _refusal(cache.get_or_set("rt-gos", lambda: dt.date(2024, 1, 1)))
    check(
        "DatabaseCache.get_or_set refuses a date its default_func computed",
        "(date) is not a JSON value" in text,
        text or "accepted",
    )
    check("and wrote no row for it", await _row_count(db, "rt-gos") == 0)


async def test_a_two_tier_refusal_never_reaches_l1(db: Database) -> None:
    for fail_silently in (False, True):
        tier = TwoTierCache(
            LocMemCache(max_size=16),
            DatabaseCache(db, default_ttl=300),
            fail_silently=fail_silently,
        )
        label = f"fail_silently={fail_silently}"
        text = await _refusal(tier.aset("rt-tier", uuid.UUID(int=7)))
        check(
            f"TwoTierCache.aset refuses a UUID ({label})",
            "(UUID) is not a JSON value" in text,
            text or "accepted",
        )
        check(
            f"and L1 holds nothing for the key ({label})",
            tier.l1.get("rt-tier") is None,
            repr(tier.l1.get("rt-tier")),
        )
        await tier.aset("rt-tier", {"kept": 1})
        await _refusal(tier.aset("rt-tier", {"kept": decimal.Decimal(2)}))
        l1 = tier.l1.get("rt-tier")
        l2 = await tier.l2.get("rt-tier")
        check(
            f"a refused overwrite leaves both tiers holding the value before it ({label})",
            l1 == {"kept": 1} and l2 == {"kept": 1},
            f"L1 {l1!r}, L2 {l2!r}",
        )
        await tier.aclear()

    tier = TwoTierCache(LocMemCache(max_size=16), DatabaseCache(db, default_ttl=300))
    try:
        tier.set("rt-sync", {"a": 1})
        outcome = "accepted"
    except RuntimeError as exc:
        outcome = f"RuntimeError: {exc}"
    check(
        "a sync set over an async L2 is refused rather than dropping the L2 write",
        outcome.startswith("RuntimeError") and tier.l1.get("rt-sync") is None,
        outcome,
    )


async def test_cached_over_a_database_cache_refuses_a_non_json_result(
    db: Database,
) -> None:
    backend = DatabaseCache(db, default_ttl=300)
    calls: list[int] = []

    @cached(ttl=300, key_prefix="rt-price", cache=backend)
    async def price(item: int) -> decimal.Decimal:
        calls.append(item)
        return decimal.Decimal("9.99")

    text = await _refusal(price(1))
    check(
        "@cached over a DatabaseCache refuses a Decimal result by name",
        "(Decimal) is not a JSON value" in text,
        text or "accepted",
    )

    @cached(ttl=300, key_prefix="rt-quote", cache=backend)
    async def quote(item: int) -> dict[str, str]:
        calls.append(item)
        return {"price": "9.99"}

    first = await quote(2)
    second = await quote(2)
    check(
        "and caches a JSON result as itself, calling the function once",
        first == second == {"price": "9.99"} and calls == [1, 2],
        f"{first!r} {second!r} calls={calls!r}",
    )


async def test_a_nul_str_is_refused_by_postgresql(db: Database) -> None:
    cache = DatabaseCache(db, default_ttl=300)
    try:
        await cache.set("rt-nul", "a\x00b")
        outcome = "accepted"
    except (DatabaseError, ValueError) as exc:
        outcome = f"{type(exc).__name__}: {exc}"
    check(
        "a str holding U+0000, which jsonb cannot store, is refused",
        outcome != "accepted" and await _row_count(db, "rt-nul") == 0,
        outcome,
    )


async def _setup(db: Database) -> None:
    await create_table_for_model(DatabaseCacheEntry, db=db)
    await db.execute("DELETE FROM hyper_cache")
    await ensure_session_tables(db, drop=True)
    await create_table_for_model(RtCarrierRow, db=db, drop=True)


def main() -> bool:
    loop = asyncio.new_event_loop()
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(_setup(db))
        run_audit(_codecs(_Harness(loop, db)), KNOWN_OPEN, CORPUS)
        loop.run_until_complete(test_the_database_cache_refuses_before_a_row_exists(db))
        loop.run_until_complete(test_a_two_tier_refusal_never_reaches_l1(db))
        loop.run_until_complete(
            test_cached_over_a_database_cache_refuses_a_non_json_result(db)
        )
        loop.run_until_complete(test_a_nul_str_is_refused_by_postgresql(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
