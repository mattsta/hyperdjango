#!/usr/bin/env python3
# hyper-test: unit
"""hyperdjango.buildonce.BuildOnceCache — build once, keep for the process.

Proves:
  - a miss answers None; a stored value is returned by identity afterwards;
  - a value belongs to the database it was built from: the same row id in two
    databases keeps two values, each reader gets its own database's, a lookup
    naming no database reads the default's, two handles to one database share
    one shelf, the cap bounds all databases together, and a database whose
    pool is not open (so it cannot be named) is refused by the cache's name.
    Databases here declare their source as a test double does;
    ``test_buildonce_per_database`` proves the same against two real servers'
    identities;
  - first build wins: a second put for the same key returns the FIRST value,
    so every caller holds one object;
  - the cap refuses, never evicts: past capacity a put hands back its own
    value uncached, earlier entries stay, and ``overflowed`` counts it;
  - stored keys and values are pinned (legal only because nothing is evicted),
    and the entry table is pinned;
  - a stored value is pinned WITH the immutable graph a reader reads through
    it (every frozen dataclass field, tuple member, scalar, and the dicts a
    frozen field holds), and nothing else: a mutable object it holds, and a
    dict stored as the value itself, keep ordinary contents;
  - a capacity below one is refused by name;
  - eight threads racing puts for the same keys all end up holding the same
    object per key;
  - a cache's name is its identity: a malformed name and a second cache under
    a declared name are refused, and ``build_once_stats`` lists every cache;
  - lookups are counted per cache as hit/miss in
    ``hyperdjango_buildonce_lookups_total`` while telemetry is on, and the
    drain sampler publishes entries, capacity and refused stores per cache;
  - the doctor's ``perf/buildonce`` warns naming a cache that refused a
    store, read from a scrape, and passes when none did.

Peak RSS: 152 MB from the run JSON (the doctor and telemetry modules it
imports; the caches hold a handful of small objects).
"""

import threading
from dataclasses import dataclass
from decimal import Decimal

from hyperdjango.buildonce import (
    BuildOnceCache,
    _capacity,
    _entries,
    _lookups_total,
    _overflowed,
    build_once_stats,
)
from hyperdjango.database import CacheSource, Database, set_db
from hyperdjango.doctor._checks_perf import check_buildonce, evaluate_buildonce
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.immortal import immortal, is_immortal
from hyperdjango.telemetry.metrics import (
    _run_samplers,
    collect_prometheus_text,
    disable,
    enable,
)
from hyperdjango.testkit import check, finish, run_main

THREADS = 8
KEYS = 64


def _declared(tag: str, url: str) -> tuple[CacheSource, Database]:
    """A Database whose source is declared rather than asked of a server, as a
    test double's is: the cache names it with no pool open."""
    source = immortal(CacheSource(immortal(f"{tag}\x1f"), immortal(tag)))
    db = Database(url)
    db.cache_source = source
    return source, db


_SOURCE_DEFAULT, _DEFAULT_DB = _declared("unit-default", "postgresql://localhost/d")
_SOURCE_A, _DB_A = _declared("unit-a", "postgresql://localhost/a")
_SOURCE_B, _DB_B = _declared("unit-b", "postgresql://localhost/b")
# A second handle to database A: another object, another URL spelling, the
# same identity.
_DB_A_AGAIN = Database("postgresql://127.0.0.1/a")
_DB_A_AGAIN.cache_source = _SOURCE_A


def test_identity_and_first_wins() -> None:
    print("\n== identity, first build wins ==")
    cache: BuildOnceCache[int, tuple[str, int]] = BuildOnceCache("t", 4)
    check("a miss answers None", cache.get(1000) is None)
    # Built at run time: a code constant is already immortal on this build.
    key = int("1000")
    first = ("built", key)
    check("neither key nor value is pinned before the store", not is_immortal(first))
    stored = cache.put(key, first)
    check("put returns the value it stored", stored is first)
    check("get returns the same object", cache.get(1000) is first)
    again = cache.put(1000, ("built", 1000))
    check("a second put keeps the first value", again is first)
    check("stored value is pinned", is_immortal(first))
    check("stored key is pinned", is_immortal(next(iter(cache.on()._entries))))
    check("the entry table is pinned", is_immortal(cache.on()._entries))
    check(
        "the cache itself is pinned (process-lifetime by its registration)",
        is_immortal(cache),
    )
    check(
        "the default database's shelf and the shelf table are pinned",
        is_immortal(cache.on()) and is_immortal(cache._shelves),
    )
    check(
        "a shelf is one object for the life of the process",
        cache.on() is cache.on() is cache.on(_DEFAULT_DB),
    )


def test_databases_are_shelves() -> None:
    print("\n== a value belongs to the database it was built from ==")
    cache: BuildOnceCache[int, str] = BuildOnceCache("per.db", 4)
    key = int("7")
    from_a = _runtime("built from row 7 in database A")
    from_b = _runtime("built from row 7 in database B")
    check(
        "a value stored for database A is not found in database B",
        cache.put(key, from_a, _DB_A) is from_a and cache.get(key, _DB_B) is None,
    )
    check(
        "the same row id in database B stores its own value",
        cache.put(key, from_b, _DB_B) is from_b,
    )
    check(
        "each database's reader gets its own database's value",
        cache.get(key, _DB_A) is from_a
        and cache.get(key, _DB_B) is from_b
        and cache.on(_DB_A).get(key) is from_a
        and cache.on(_DB_B).get(key) is from_b,
    )
    check(
        "the default database has neither",
        cache.get(key) is None and cache.on().get(key) is None,
    )
    check(
        "a second handle to database A shares A's shelf",
        cache.on(_DB_A_AGAIN) is cache.on(_DB_A)
        and cache.get(key, _DB_A_AGAIN) is from_a,
    )
    check(
        "the shelf is named by the database's source",
        cache.on(_DB_A).source is _SOURCE_A and cache.on(_DB_B).source is _SOURCE_B,
    )
    stats = cache.stats()
    check(
        "size counts every database's entries; databases counts the shelves",
        len(cache) == 2 and stats.size == 2 and stats.databases == 3,
        str(stats),
    )
    cache.put(int("8"), _runtime("a"), _DB_A)
    cache.put(int("9"), _runtime("b"))
    refused = _runtime("past the cap")
    check(
        "the cap bounds the cache across databases",
        cache.put(int("10"), refused, _DB_B) is refused
        and cache.get(int("10"), _DB_B) is None
        and cache.stats().overflowed == 1,
        str(cache.stats()),
    )
    unopened = Database("postgresql://localhost/buildonce_never_opened")
    named = ""
    try:
        cache.on(unopened)
    except RuntimeError as exc:
        named = str(exc)
    check(
        "a database whose pool is not open cannot be named, and is refused",
        "'per.db'" in named and "not open" in named,
        named,
    )


@dataclass(frozen=True, slots=True)
class _Price:
    amount: Decimal
    unit: str


@dataclass(slots=True)
class _Scratch:
    """Mutable: what it holds is not declared fixed, so it is not walked."""

    notes: list[str]


@dataclass(frozen=True, slots=True)
class _Card:
    prices: tuple[_Price, ...]
    by_unit: dict[str, tuple[_Price, ...]]
    scratch: _Scratch


def _runtime(text: str) -> str:
    """A string built at run time: a code constant is already immortal."""
    return "".join([text[:1], text[1:]])


def test_value_graph_pinned() -> None:
    print("\n== a stored value is pinned with the graph it is read through ==")
    cache: BuildOnceCache[int, _Card] = BuildOnceCache("graph", 4)
    price = _Price(Decimal(_runtime("0.37")), _runtime("tokens"))
    by_unit = {_runtime("tokens"): (price,)}
    note = _runtime("draft")
    scratch = _Scratch([note])
    card = _Card((price,), by_unit, scratch)
    check("nothing is pinned before the store", not is_immortal(price.amount))
    cache.put(int("7000"), card)
    reached = {
        "the value": card,
        "a tuple field": card.prices,
        "a frozen member": price,
        "a Decimal leaf": price.amount,
        "a str leaf": price.unit,
        "a dict a frozen field holds": card.by_unit,
        "that dict's key": next(iter(card.by_unit)),
        "that dict's value": card.by_unit[price.unit],
    }
    for label, node in reached.items():
        check(f"{label} is pinned", is_immortal(node))
    check(
        "a mutable object the value holds is left ordinary, and not walked",
        not is_immortal(scratch)
        and not is_immortal(scratch.notes)
        and not is_immortal(note),
    )
    held = [_runtime("row")]
    loose = {_runtime("rows"): held}
    cache.put(int("7001"), loose)
    check(
        "a dict stored as the value is pinned but its contents are not walked",
        is_immortal(loose) and not is_immortal(held),
    )


def test_cap_refuses_never_evicts() -> None:
    print("\n== the cap refuses, never evicts ==")
    cache: BuildOnceCache[int, str] = BuildOnceCache("cap", 2)
    a = cache.put(5000, "a" * 3)
    b = cache.put(5001, "b" * 3)
    c_value = "c" * 3
    c = cache.put(5002, c_value)
    stats = cache.stats()
    check(
        "past capacity the put hands its value back uncached",
        c is c_value and cache.get(5002) is None,
    )
    check(
        "earlier entries stay",
        cache.get(5000) is a and cache.get(5001) is b and len(cache) == 2,
    )
    check(
        "stats count the refused store",
        stats.size == 2 and stats.capacity == 2 and stats.overflowed == 1,
        str(stats),
    )
    refused: ValueError | None = None
    try:
        BuildOnceCache("zero", 0)
    except ValueError as exc:
        refused = exc
    check(
        "a capacity below one is refused by name",
        refused is not None and "'zero'" in str(refused),
    )


def test_concurrent_first_wins() -> None:
    print("\n== racing puts share one object per key ==")
    cache: BuildOnceCache[int, list[int]] = BuildOnceCache("race", KEYS)
    seen: list[list[list[int]]] = [[] for _ in range(THREADS)]
    barrier = threading.Barrier(THREADS)

    def worker(slot: int) -> None:
        barrier.wait()
        for key in range(10_000, 10_000 + KEYS):
            found = cache.get(key)
            if found is None:
                found = cache.put(key, [key, slot])
            seen[slot].append(found)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    same = all(
        all(seen[slot][i] is seen[0][i] for slot in range(THREADS)) for i in range(KEYS)
    )
    check(f"{THREADS} threads hold one object per key", same)
    check("every key stored once", len(cache) == KEYS, str(len(cache)))


def test_named_identity() -> None:
    print("\n== a cache's name is its identity ==")
    malformed: list[str] = []
    for bad in ("", "Upper", "9lead", "has space", "x" * 65):
        try:
            BuildOnceCache(bad, 1)
        except ValueError as exc:
            malformed.append(str(exc))
    check("malformed names are refused", len(malformed) == 5, str(malformed))
    BuildOnceCache("owner.twice", 1)
    duplicate = ""
    try:
        BuildOnceCache("owner.twice", 1)
    except ValueError as exc:
        duplicate = str(exc)
    check(
        "a second cache under a declared name is refused, naming it",
        "'owner.twice'" in duplicate,
        duplicate,
    )
    names = [stats.name for stats in build_once_stats()]
    check(
        "build_once_stats lists every declared cache, by name",
        names == sorted(names) and {"t", "cap", "race", "owner.twice"} <= set(names),
        str(names),
    )


def test_telemetry() -> None:
    print("\n== lookups counted, fill sampled ==")
    lookups, entries, capacity, overflowed = (
        _lookups_total,
        _entries,
        _capacity,
        _overflowed,
    )
    cache: BuildOnceCache[int, str] = BuildOnceCache("tel.cache", 1)
    enable()
    try:
        cache.get(1)
        cache.put(1, "one")
        cache.get(1)
        cache.get(1)
        cache.put(2, "two")
        _run_samplers()
    finally:
        disable()
    check(
        "a miss and two hits are counted against the cache's name",
        lookups.value(("tel.cache", "miss")) == 1
        and lookups.value(("tel.cache", "hit")) == 2,
        f"miss={lookups.value(('tel.cache', 'miss'))} "
        f"hit={lookups.value(('tel.cache', 'hit'))}",
    )
    cache.get(1)
    check(
        "with telemetry off a lookup is not counted",
        lookups.value(("tel.cache", "hit")) == 2,
    )
    check(
        "the sampler publishes entries, capacity and refused stores",
        entries.value(("tel.cache",)) == 1
        and capacity.value(("tel.cache",)) == 1
        and overflowed.value(("tel.cache",)) == 1,
        f"{entries.value(('tel.cache',))} {capacity.value(('tel.cache',))} "
        f"{overflowed.value(('tel.cache',))}",
    )

    text = collect_prometheus_text().decode()
    ctx = DoctorContext(metrics_text=text, metrics_status=200)
    (result,) = check_buildonce(ctx)
    check(
        "the doctor warns from a scrape, naming the full caches",
        result.status is CheckStatus.WARN
        and "tel.cache (1)" in result.message
        and "cap (1)" in result.message,
        result.message,
    )
    calm = evaluate_buildonce({"a.cache": 0.0, "b.cache": 0.0})
    check(
        "and passes when no cache refused a store",
        calm.status is CheckStatus.PASS and "2 BuildOnceCache" in calm.message,
        calm.message,
    )
    (skipped,) = check_buildonce(DoctorContext(metrics_status=404))
    check(
        "with no exposition it skips with the reason",
        skipped.status is CheckStatus.SKIP,
        skipped.message,
    )


def main() -> bool:
    # The process default database: what a lookup that names none reads.
    set_db(_DEFAULT_DB)
    test_identity_and_first_wins()
    test_databases_are_shelves()
    test_value_graph_pinned()
    test_cap_refuses_never_evicts()
    test_concurrent_first_wins()
    test_named_identity()
    test_telemetry()
    return finish()


if __name__ == "__main__":
    run_main(main)
