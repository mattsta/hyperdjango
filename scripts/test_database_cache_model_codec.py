"""DatabaseCache binds its column as the ORM does and reaps through retention.

What was wrong. ``DatabaseCache`` wrote ``hyper_cache.value`` with its own
JSON encoder — every value turned into document text by hand with
``json_dumps_bind`` — beside the ORM's writer for the same column of the same
model (``DatabaseCacheEntry.value``), which binds a str as its JSON text and
hands a dict or list to the driver. Two spellings of one column, kept in step
by nothing. And it deleted its expired rows with its own unbatched ``DELETE``
beside the model's ``Meta.retention``, which the platform sweeper runs in
bounded batches and counts. Both were hand-rolled because the class lived in
``hyperdjango.cache``, which the model layer imports while it is still
loading, so the class could not name its own model.

What the fix is. ``DatabaseCache`` moved to ``hyperdjango.database_cache``,
above the model layer: a value is refused by name unless it is a JSON value,
then bound through ``stored_container_value`` over the model's JSON writers;
the write path's periodic reap and ``cleanup()`` are ``retention.expire`` on
the model.

What this proves. For strings that are not JSON, strings that spell another
JSON type, the empty string, numbers, a boolean, a dict, a list and None: the
value a cache ``set`` stored reads back as itself, and the stored document is
byte-identical to the one an ORM ``save()`` of the same value stores. A
Decimal, a tuple, an enum member and NaN are refused with no row written. A
write that finds the reap due deletes the expired rows through retention (the
retention counter for ``hyper_cache`` moves) and keeps the live ones, and
``cleanup()`` returns how many it deleted.

Run: uv run hyper-test database_cache_model_codec
"""

# hyper-test: db_isolated

import asyncio
import decimal
import enum
from datetime import UTC, datetime, timedelta

from hyperdjango.database import Database, set_db
from hyperdjango.database_cache import DatabaseCache
from hyperdjango.models import create_table_for_model
from hyperdjango.query_cache_versions import DatabaseCacheEntry
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.types import JSONValue

DB_URL = isolated_database_url()

VALUES: tuple[JSONValue, ...] = (
    "done",
    "12",
    "[1]",
    "true",
    "null",
    "",
    'say "hi"\n',
    12,
    1.5,
    True,
    {"state": "done", "n": 3, "nested": ["x", None]},
    ["a", 1, None],
    None,
)


class Colour(enum.StrEnum):
    RED = "red"


REFUSED: tuple[tuple[str, object], ...] = (
    ("a Decimal", decimal.Decimal("1.10")),
    ("a tuple", (1, 2)),
    ("an enum member", Colour.RED),
    ("NaN", float("nan")),
    ("NaN inside a dict", {"x": float("nan")}),
)


def _same(want: JSONValue, got: JSONValue) -> bool:
    if type(want) is not type(got):
        return False
    if isinstance(want, dict):
        return want.keys() == got.keys() and all(_same(want[k], got[k]) for k in want)
    if isinstance(want, list):
        return len(want) == len(got) and all(
            _same(w, g) for w, g in zip(want, got, strict=True)
        )
    return want == got


async def _stored_text(db: Database, key: str) -> str | None:
    return await db.query_val("SELECT value::text FROM hyper_cache WHERE key = $1", key)


async def _one_codec(db: Database, cache: DatabaseCache) -> None:
    print("\n=== one spelling of the column ===")
    far = datetime.now(UTC) + timedelta(days=1)
    for i, value in enumerate(VALUES):
        await cache.set(f"v{i}", value, ttl=600)
        got = await cache.get(f"v{i}", default="<missing>")
        check(f"{value!r}: reads back as itself", _same(value, got), f"{got!r}")
        orm_row = DatabaseCacheEntry(key=f"orm{i}", value=value, expires_at=far)
        await orm_row.save()
        cache_text = await db.query_val(
            "SELECT value::text FROM hyper_cache WHERE key LIKE $1",
            f"%v{i}",
        )
        orm_text = await _stored_text(db, f"orm{i}")
        check(
            f"{value!r}: the cache stores the document the ORM stores",
            cache_text == orm_text,
            f"cache={cache_text!r} orm={orm_text!r}",
        )


async def _refusals(db: Database, cache: DatabaseCache) -> None:
    print("\n=== values the column cannot give back ===")
    for label, value in REFUSED:
        before = await db.query_val("SELECT COUNT(*) FROM hyper_cache")
        try:
            await cache.set(f"bad:{label}", value)
            outcome = "stored"
        except (ValueError, TypeError) as exc:
            outcome = f"refused: {exc}"
        after = await db.query_val("SELECT COUNT(*) FROM hyper_cache")
        check(
            f"{label} is refused by name, nothing written",
            outcome.startswith("refused") and after == before,
            f"{outcome}; rows {before} -> {after}",
        )


def _retention_deleted() -> float:
    for line in collect_prometheus_text().decode("utf-8").splitlines():
        if line.startswith("hyperdjango_retention_rows_deleted_total") and (
            'table="hyper_cache"' in line
        ):
            return float(line.rpartition(" ")[2])
    return 0.0


async def _reaped_through_retention(db: Database) -> None:
    print("\n=== expired rows go through the model's retention ===")
    await db.execute("DELETE FROM hyper_cache")
    # An interval far below any await, so the first write finds the reap due.
    cache = DatabaseCache(db, default_ttl=600, reap_interval_seconds=1e-9)
    past = datetime.now(UTC) - timedelta(hours=1)
    for i in range(3):
        await DatabaseCacheEntry(key=f"gone{i}", value=i, expires_at=past).save()
    enable()
    try:
        before = _retention_deleted()
        await cache.set("live", "kept")
        after = _retention_deleted()
    finally:
        disable()
    keys = sorted(str(r["key"]) for r in await db.query("SELECT key FROM hyper_cache"))
    check(
        "the write's reap deleted the expired rows and kept the live one",
        len(keys) == 1 and keys[0].endswith("live"),
        f"{keys}",
    )
    check(
        "through retention: its counter for hyper_cache moved by three",
        after - before == 3.0,
        f"{before} -> {after}",
    )
    await DatabaseCacheEntry(key="gone-again", value=1, expires_at=past).save()
    removed = await cache.cleanup()
    check("cleanup() says how many it deleted", removed == 1, f"{removed!r}")


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(DatabaseCacheEntry, db=db, drop=True)
        cache = DatabaseCache(db, default_ttl=600)
        await _one_codec(db, cache)
        await _refusals(db, cache)
        await _reaped_through_retention(db)
    finally:
        await db.execute("DROP TABLE IF EXISTS hyper_cache CASCADE")
        await db.disconnect()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
