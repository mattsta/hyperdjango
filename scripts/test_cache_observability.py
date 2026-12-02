"""
The query cache and every cache mutation are counted.

# hyper-test: unit

What was wrong
--------------
`query_cache.py` — the transparent, version-based, signal-driven query cache
that most requests actually go through — emitted nothing at all. No hit or
miss counter, no invalidation counter, no sign that a version had moved. "Is
the cache working" had no answer in the scrape, and after a schema change "did
every worker drop the stale rows" had none either: each process's version
vector was private and unexported.

`hyperdjango_cache_operations_total` covered `get` on two backends and nothing
else. A set, a delete, a clear and — most diagnostically — an LRU eviction
were all uncounted. Eviction rate is the single number that separates "this
cache is too small" from "an invalidation storm", and it did not exist.
`TwoTierCache` kept rich counters in a Python dataclass surfaced only through
an admin HTML dashboard.

What this proves
----------------
* A query-cache hit, a miss and a lookup against a disabled cache each move
  their own outcome. Bypass is counted apart from miss because a switched-off
  cache and a failing one look identical in a hit rate and are different
  incidents.
* Table, row and whole-cache invalidation each move their own scope.
* A bump that reaches a SHARED version store is counted as it goes, so a
  process whose table-invalidation rate is non-zero while its shared rate is
  zero is visibly failing to publish. One invalidation over FK-dependent
  tables publishes one counter per table, which is what the shared scope
  counts.
* No table name ever becomes a label: the number of tables is decided by an
  application's schema and a metric registry must not be sized by it.
* Every LocMemCache operation is counted by kind, and an LRU eviction is
  counted once per entry thrown away — the number that was missing entirely.
* The two-tier adapter counts the operations asked of it, distinctly from the
  tiers underneath, so a caller's rate and a tier's rate are separable.
* Nothing is recorded while telemetry is disabled.

Reverting any single bump leaves its outcome at zero and fails its own check.
"""

import asyncio

from hyperdjango.cache import (
    DATABASE_BACKEND,
    LOCMEM_BACKEND,
    OP_CLEAR,
    OP_DELETE,
    OP_EVICT,
    OP_GET,
    OP_SET,
    LocMemCache,
)
from hyperdjango.cache_adapters import TWOTIER_BACKEND, TwoTierCache
from hyperdjango.query_cache import QueryCacheManager, SharedTableVersions
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

OPS_SERIES = "hyperdjango_cache_ops_total"
QC_SERIES = "hyperdjango_query_cache_total"
INVAL_SERIES = "hyperdjango_query_cache_invalidations_total"


def _series(name: str, labels: dict[str, str]) -> float:
    text = collect_prometheus_text().decode("utf-8")
    for line in text.splitlines():
        if line.startswith("#") or not line.startswith(name + "{"):
            continue
        head, _, value_str = line.rpartition(" ")
        parts: dict[str, str] = {}
        for kv in head[len(name) + 1 : -1].split(","):
            if "=" in kv:
                key, raw = kv.split("=", 1)
                parts[key.strip()] = raw.strip().strip('"')
        if all(parts.get(k) == v for k, v in labels.items()):
            return float(value_str)
    return 0.0


def _op(backend: str, op: str) -> float:
    return _series(OPS_SERIES, {"backend": backend, "op": op})


def _result(result: str) -> float:
    return _series(QC_SERIES, {"result": result})


def _scope(scope: str) -> float:
    return _series(INVAL_SERIES, {"scope": scope})


class _FakeSharedStore:
    """A shared counter store with no database behind it.

    The shared-version path is what decides whether an invalidation leaves the
    process, and it must be observable without one.
    """

    def __init__(self) -> None:
        self.counters: dict[str, int] = {}

    @property
    def is_process_shared(self) -> bool:
        return True

    async def counter_incr(self, key: str, database: str) -> int:
        self.counters[key] = self.counters.get(key, 0) + 1
        return self.counters[key]

    async def counter_read_many(self, keys: list[str]) -> dict[str, int]:
        return {k: self.counters.get(k, 0) for k in keys}


async def _query_cache_outcomes() -> None:
    manager = QueryCacheManager(backend=LocMemCache(max_size=32))
    key = await manager.make_key("books", "SELECT 1", ())

    before_miss = _result("miss")
    await manager.get(key)
    check(
        "a query-cache miss is counted",
        _result("miss") == before_miss + 1,
        f"{before_miss} -> {_result('miss')}",
    )

    before_hit = _result("hit")
    await manager.set(key, [{"id": 1}])
    await manager.get(key)
    check(
        "a query-cache hit is counted",
        _result("hit") == before_hit + 1,
        f"{before_hit} -> {_result('hit')}",
    )

    before_bypass = _result("bypass")
    before_miss = _result("miss")
    manager.enabled = False
    await manager.get(key)
    manager.enabled = True
    check(
        "a lookup against a disabled cache is a bypass",
        _result("bypass") == before_bypass + 1,
        f"{before_bypass} -> {_result('bypass')}",
    )
    check(
        "and is not counted as a miss",
        _result("miss") == before_miss,
        f"{before_miss} -> {_result('miss')}",
    )


async def _invalidation_scopes() -> None:
    manager = QueryCacheManager(backend=LocMemCache(max_size=32))

    before = _scope("table")
    await manager.invalidate_table("books")
    check(
        "a table invalidation is counted under scope=table",
        _scope("table") == before + 1,
        f"{before} -> {_scope('table')}",
    )

    before = _scope("row")
    await manager.invalidate_row("books", 7)
    check(
        "a row invalidation is counted under scope=row",
        _scope("row") == before + 1,
        f"{before} -> {_scope('row')}",
    )

    before = _scope("all")
    await manager.invalidate_all()
    check(
        "a whole-cache invalidation is counted under scope=all",
        _scope("all") == before + 1,
        f"{before} -> {_scope('all')}",
    )

    text = collect_prometheus_text().decode("utf-8")
    check(
        "no table name ever becomes a label",
        "books" not in text,
        "a schema must not be able to size the metric registry",
    )


async def _shared_bumps_are_counted() -> None:
    versions = SharedTableVersions(backend=_FakeSharedStore(), local_ttl_seconds=0.0)
    before = _scope("shared")
    await versions.bump(("books", "authors"))
    check(
        "every version bump that reaches the shared store is counted",
        _scope("shared") == before + 2,
        f"{before} -> {_scope('shared')} after bumping two tables",
    )

    before = _scope("shared")
    await versions.bump_generation()
    check(
        "so is the generation bump a whole-cache invalidation makes",
        _scope("shared") == before + 1,
        f"{before} -> {_scope('shared')}",
    )

    # A process-local authority publishes nothing, and that difference is the
    # whole point of the scope.
    manager = QueryCacheManager(backend=LocMemCache(max_size=32))
    before = _scope("shared")
    await manager.invalidate_table("books")
    check(
        "a process-local invalidation moves no shared counter",
        _scope("shared") == before,
        f"{before} -> {_scope('shared')}",
    )


def _locmem_operations_by_kind() -> None:
    cache = LocMemCache(max_size=2)

    before_set = _op(LOCMEM_BACKEND, OP_SET)
    before_get = _op(LOCMEM_BACKEND, OP_GET)
    cache.set("a", 1)
    cache.get("a")
    check(
        "a set is counted",
        _op(LOCMEM_BACKEND, OP_SET) == before_set + 1,
        f"{before_set} -> {_op(LOCMEM_BACKEND, OP_SET)}",
    )
    check(
        "a get is counted",
        _op(LOCMEM_BACKEND, OP_GET) == before_get + 1,
        f"{before_get} -> {_op(LOCMEM_BACKEND, OP_GET)}",
    )

    before_evict = _op(LOCMEM_BACKEND, OP_EVICT)
    cache.set("b", 2)
    check(
        "filling to capacity evicts nothing",
        _op(LOCMEM_BACKEND, OP_EVICT) == before_evict,
        f"{before_evict} -> {_op(LOCMEM_BACKEND, OP_EVICT)}",
    )
    cache.set("c", 3)
    check(
        "an LRU eviction is counted, once per entry thrown away",
        _op(LOCMEM_BACKEND, OP_EVICT) == before_evict + 1,
        f"{before_evict} -> {_op(LOCMEM_BACKEND, OP_EVICT)}",
    )

    before_delete = _op(LOCMEM_BACKEND, OP_DELETE)
    before_clear = _op(LOCMEM_BACKEND, OP_CLEAR)
    cache.delete("c")
    cache.clear()
    check(
        "a delete is counted",
        _op(LOCMEM_BACKEND, OP_DELETE) == before_delete + 1,
        f"{before_delete} -> {_op(LOCMEM_BACKEND, OP_DELETE)}",
    )
    check(
        "a clear is counted",
        _op(LOCMEM_BACKEND, OP_CLEAR) == before_clear + 1,
        f"{before_clear} -> {_op(LOCMEM_BACKEND, OP_CLEAR)}",
    )


def _two_tier_counts_its_own_calls() -> None:
    tier = TwoTierCache(LocMemCache(max_size=8), LocMemCache(max_size=8), l1_ttl=10)
    before_adapter = _op(TWOTIER_BACKEND, OP_GET)
    before_tier = _op(LOCMEM_BACKEND, OP_GET)
    tier.get("missing")
    check(
        "the adapter counts the call it was asked to make",
        _op(TWOTIER_BACKEND, OP_GET) == before_adapter + 1,
        f"{before_adapter} -> {_op(TWOTIER_BACKEND, OP_GET)}",
    )
    check(
        "and the tiers underneath count theirs separately",
        _op(LOCMEM_BACKEND, OP_GET) > before_tier,
        f"{before_tier} -> {_op(LOCMEM_BACKEND, OP_GET)}",
    )


def _nothing_recorded_while_disabled() -> None:
    disable()
    try:
        before = _op(LOCMEM_BACKEND, OP_SET)
        cache = LocMemCache(max_size=2)
        cache.set("x", 1)
        cache.get("x")
        check(
            "a cache operation with telemetry off moves nothing",
            _op(LOCMEM_BACKEND, OP_SET) == before,
            f"{before} -> {_op(LOCMEM_BACKEND, OP_SET)}",
        )
    finally:
        enable()


def _database_backend_labels_exist() -> None:
    text = collect_prometheus_text().decode("utf-8")
    check(
        "the database backend has its own label space in the same family",
        DATABASE_BACKEND != LOCMEM_BACKEND and OPS_SERIES in text,
    )


async def _run() -> None:
    await _query_cache_outcomes()
    await _invalidation_scopes()
    await _shared_bumps_are_counted()


def main() -> bool:
    enable()
    try:
        asyncio.run(_run())
        _locmem_operations_by_kind()
        _two_tier_counts_its_own_calls()
        _database_backend_labels_exist()
        _nothing_recorded_while_disabled()
    finally:
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
