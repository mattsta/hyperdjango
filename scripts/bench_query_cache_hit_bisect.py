"""What a query-cache HIT costs at width, taken apart one step at a time.

``bench_query_cache_hit_scaling.py`` measures the whole hit at two row counts
and answers "does it scale" (it does not: about 1.5x across twenty-four threads
against a control near 6x, and the same at ten rows as at a hundred, so the cost
is per HIT and not per row). This file answers "which part", by measuring the
steps of one hit separately in ONE process, one after another, so an answer does
not depend on the machine being equally busy an hour apart.

``all_hit``             the shipped shape: ``await qs.all()`` against a warm
                        cache, which is key construction, the manager, the
                        backend, and handing the cached list back.
``all_hit_list_copy``   the same with ``list(result)`` after it — the roughly
                        fifty-nanosecond copy of the LIST (not the rows) that
                        the ledger asks about, measured from the caller's side
                        with no change to the platform.
``manager_get``         ``QueryCacheManager.get`` alone, with the key built
                        once: the enabled test, the backend call, the stats
                        counter and the metric.
``backend_get``         ``LocMemCache.get`` alone — the mutex the backend takes
                        and the LRU reordering it does under it.
``backend_get_own``     the same call against a backend this thread owns,
                        holding the same cached list. The ONLY difference from
                        ``backend_get`` is whether the mutex is shared, so the
                        pair prices the mutex and nothing else.
``dict_get_own``        a plain dict read of the same list from a dict this
                        thread owns: the floor, with neither mutex nor LRU.
``make_key``            ``QueryCacheManager.make_key`` alone: the version read,
                        the MD5 over the SQL and parameters, and the key string.
``rows_touch``          reading one attribute off every row of the cached list,
                        which is what a caller does with a hit. This is where a
                        per-ROW cost would show, and the pair with ``all_hit``
                        says whether the rows or the hit is the ceiling.

Needs PostgreSQL (``DATABASE_URL``; default
``postgres://localhost/hyperdjango_bench``) to seed the rows once. Every arm
gives each thread its own event loop and its own queryset; the cache, its
backend and the cached rows are shared, because that is what an application
shares and therefore what is being asked about.

Usage:
    uv run python scripts/bench_query_cache_hit_bisect.py --label before
    uv run python scripts/bench_query_cache_hit_bisect.py --compare before after
    uv run python scripts/bench_query_cache_hit_bisect.py --only backend_get backend_get_own

Writes ``logs/query_cache_hit_bisect_<label>.json`` and prints the table.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.cache import LocMemCache  # noqa: E402
from hyperdjango.database import Database, get_db, set_db  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.native._crypto import md5_hex_truncated  # noqa: E402
from hyperdjango.query_cache import (  # noqa: E402
    cache_source_of,
    configure_query_cache,
    get_query_cache,
)

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)
ROWS = 100
#: Hits per measured call, so event-loop entry is amortised the same way on
#: every arm and every point.
BATCH = 32
TABLE = "bench_query_cache_hit_bisect"

CREATE = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    id integer PRIMARY KEY,
    title varchar(80) NOT NULL,
    body text NOT NULL,
    score integer NOT NULL,
    ratio double precision NOT NULL,
    flag boolean NOT NULL
)"""


class BisectRow(Model):
    class Meta:
        table = TABLE
        cache_ttl_seconds = 300

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    body: str = Field(max_length=400)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)


def _queryset():
    return BisectRow.objects.filter(score__gte=0).order_by("id")


#: Filled by ``_seed`` before any arm runs: the cache key the warm entry lives
#: under, the SQL and parameters that key was built from, and the cached list
#: itself. Read by the arms that need to address the cache without going
#: through ``all()``.
@dataclass(frozen=True, slots=True)
class WarmEntry:
    key: str
    sql: str
    params: tuple
    table: str
    cached: list


_WARM: WarmEntry | None = None


def warm() -> WarmEntry:
    if _WARM is None:
        raise RuntimeError("the cache was not seeded before an arm ran")
    return _WARM


# Worker threads make their own event loops and none is reachable from the main
# thread afterwards, so the interpreter finalizes each one out from under its
# already-collected self-pipe sockets at exit. Recording them here — once per
# thread, off the measured loop — lets teardown close them deliberately.
_LOOPS: list[asyncio.AbstractEventLoop] = []
_LOOPS_LOCK = threading.Lock()


def _own_loop() -> asyncio.AbstractEventLoop:
    loop = asyncio.new_event_loop()
    with _LOOPS_LOCK:
        _LOOPS.append(loop)
    return loop


def _close_loops() -> None:
    with _LOOPS_LOCK:
        loops, _LOOPS[:] = list(_LOOPS), []
    for loop in loops:
        loop.close()


# ---------------------------------------------------------------------------
# The arms
# ---------------------------------------------------------------------------


def make_all_hit(_index: int) -> Callable[[int], None]:
    loop = _own_loop()
    queryset = _queryset()

    async def batch() -> None:
        for _ in range(BATCH):
            await queryset.all()

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_all_hit_list_copy(_index: int) -> Callable[[int], None]:
    """The hit plus a copy of the LIST — not of the rows it holds."""
    loop = _own_loop()
    queryset = _queryset()

    async def batch() -> None:
        for _ in range(BATCH):
            list(await queryset.all())

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_manager_get(_index: int) -> Callable[[int], None]:
    loop = _own_loop()
    entry = warm()
    cache = get_query_cache()
    key = "".join([entry.key[:1], entry.key[1:]])

    async def batch() -> None:
        for _ in range(BATCH):
            await cache.get(key)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_manager_get_own_entry(index: int) -> Callable[[int], None]:
    """``manager_get`` against an entry only this thread reads.

    The same installed manager, backend and front; the one difference from
    ``manager_get`` is that the list handed back is this thread's own, so the
    pair prices handing back the SHARED list and nothing else.
    """
    loop = _own_loop()
    entry = warm()
    cache = get_query_cache()
    key = f"{entry.key}#own{index}"
    loop.run_until_complete(cache.set(key, list(entry.cached), 300))

    async def batch() -> None:
        for _ in range(BATCH):
            await cache.get(key)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_backend_get(_index: int) -> Callable[[int], None]:
    """The shared backend's mutex and LRU reordering, with nothing above them."""
    entry = warm()
    backend = get_query_cache()._backend
    key = "".join([entry.key[:1], entry.key[1:]])

    def work(_i: int) -> None:
        for _ in range(BATCH):
            backend.get(key)

    return work


def make_backend_get_own(_index: int) -> Callable[[int], None]:
    """The same call against a backend this thread owns, holding the same list.

    The only difference from ``backend_get`` is whether the mutex is shared.
    """
    entry = warm()
    backend = LocMemCache(max_size=16)
    backend.set(entry.key, entry.cached, 300)
    key = "".join([entry.key[:1], entry.key[1:]])

    def work(_i: int) -> None:
        for _ in range(BATCH):
            backend.get(key)

    return work


def make_dict_get_own(_index: int) -> Callable[[int], None]:
    """A plain dict read of the same cached list: no mutex, no LRU."""
    entry = warm()
    store = {entry.key: entry.cached}
    key = "".join([entry.key[:1], entry.key[1:]])

    def work(_i: int) -> None:
        for _ in range(BATCH):
            store.get(key)

    return work


def make_make_key(_index: int) -> Callable[[int], None]:
    loop = _own_loop()
    entry = warm()
    cache = get_query_cache()
    sql = "".join([entry.sql[:1], entry.sql[1:]])
    params = tuple(entry.params)

    async def batch() -> None:
        for _ in range(BATCH):
            await cache.make_key(entry.table, sql, params)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_all_hit_fresh_qs(_index: int) -> Callable[[int], None]:
    """The registered ``query_cache_hit_*`` shape: the chain built per hit."""
    loop = _own_loop()

    async def batch() -> None:
        for _ in range(BATCH):
            await _queryset().all()

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_qs_chain(_index: int) -> Callable[[int], None]:
    """``filter(...).order_by(...)`` alone: two clones and the filter entry."""

    def work(_i: int) -> None:
        for _ in range(BATCH):
            _queryset()

    return work


def make_build_select_fresh(_index: int) -> Callable[[int], None]:
    """The chain plus the compiled-SQL lookup and the bind collection."""

    def work(_i: int) -> None:
        for _ in range(BATCH):
            _queryset()._build_select()

    return work


def make_involved_tables(_index: int) -> Callable[[int], None]:
    """The table list a result key is versioned by, on this thread's queryset."""
    queryset = _queryset()

    def work(_i: int) -> None:
        for _ in range(BATCH):
            queryset._get_involved_tables()

    return work


def make_result_plan(_index: int) -> Callable[[int], None]:
    """The plan lookup a hit makes: shape, then two identity-compared reads."""
    queryset = _queryset()
    sql = queryset._build_select()[0]

    def work(_i: int) -> None:
        for _ in range(BATCH):
            queryset._result_plan(sql)

    return work


def make_result_key(_index: int) -> Callable[[int], None]:
    """The result key a hit builds: version read, bind text, one string."""
    loop = _own_loop()
    queryset = _queryset()
    sql, params = queryset._build_select()
    plan = queryset._result_plan(sql)
    cache = get_query_cache()
    source = cache_source_of(get_db())
    if plan is None or source is None:
        raise RuntimeError("the bisect's queryset has no result plan or source")

    async def batch() -> None:
        for _ in range(BATCH):
            await cache.make_result_key(plan.prefix, plan.tables, params, source)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_key_repr(_index: int) -> Callable[[int], None]:
    """The key's text: the SQL and the parameter tuple's repr, encoded."""
    entry = warm()
    sql = "".join([entry.sql[:1], entry.sql[1:]])
    params = tuple(entry.params)

    def work(_i: int) -> None:
        for _ in range(BATCH):
            f"{sql}:{params}".encode()

    return work


def make_key_md5(_index: int) -> Callable[[int], None]:
    """The fingerprint over that text, through the shipped helper."""
    entry = warm()
    raw = f"{entry.sql}:{tuple(entry.params)}".encode()

    def work(_i: int) -> None:
        for _ in range(BATCH):
            md5_hex_truncated(raw, 16)

    return work


def make_rows_touch(_index: int) -> Callable[[int], None]:
    """One attribute read per row of the cached list — what a caller does next.

    A per-ROW explanation of the ceiling would show up here and nowhere else.
    """
    rows = warm().cached

    def work(_i: int) -> None:
        for _ in range(BATCH):
            total = 0
            for row in rows:
                total += row.score
            if total < 0:
                raise AssertionError

    return work


_SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("all_hit", make_all_hit),
    ("all_hit_list_copy", make_all_hit_list_copy),
    ("manager_get", make_manager_get),
    ("manager_get_own_entry", make_manager_get_own_entry),
    ("backend_get", make_backend_get),
    ("backend_get_own", make_backend_get_own),
    ("dict_get_own", make_dict_get_own),
    ("make_key", make_make_key),
    ("rows_touch", make_rows_touch),
    ("all_hit_fresh_qs", make_all_hit_fresh_qs),
    ("qs_chain", make_qs_chain),
    ("build_select_fresh", make_build_select_fresh),
    ("involved_tables", make_involved_tables),
    ("result_plan", make_result_plan),
    ("result_key", make_result_key),
    ("key_repr", make_key_repr),
    ("key_md5", make_key_md5),
)


@dataclass(frozen=True, slots=True)
class SubjectCurve:
    subject: str
    hits_per_sec: dict[int, float]
    us_per_hit: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    rows: int
    control_speedup: dict[int, float]
    curves: tuple[SubjectCurve, ...]


def _curve(name: str, result: ScalingResult) -> SubjectCurve:
    hits = {p.threads: p.ops_per_sec * BATCH for p in result.points}
    return SubjectCurve(
        subject=name,
        hits_per_sec=hits,
        us_per_hit={n: (n / v) * 1e6 for n, v in hits.items()},
        speedup={n: result.speedup_at(n) for n in hits},
    )


async def _seed(db: Database) -> WarmEntry:
    await db.execute(CREATE)
    await db.execute(f"TRUNCATE {TABLE}")
    body = "x" * 200
    for i in range(ROWS):
        await db.execute(
            f"INSERT INTO {TABLE} (id, title, body, score, ratio, flag) "
            f"VALUES ($1, $2, $3, $4, $5, $6)",
            i,
            f"row-{i}",
            body,
            i,
            i / 7.0,
            i % 2 == 0,
        )
    cache = get_query_cache()
    await cache.invalidate_all()
    queryset = _queryset()
    sql, params = queryset._build_select()
    cached = await queryset.all()
    key = await cache.make_key(BisectRow._meta.table, sql, tuple(params))
    return WarmEntry(
        key=key,
        sql=sql,
        params=tuple(params),
        table=BisectRow._meta.table,
        cached=cached,
    )


async def measure(
    label: str, seconds: float, repeats: int, only: tuple[str, ...]
) -> ScalingReport:
    global _WARM
    if only:
        known = {name for name, _ in _SUBJECTS}
        unknown = sorted(set(only) - known)
        if unknown:
            raise SystemExit(
                f"--only names {unknown}, which this file does not measure. "
                f"Known arms: {sorted(known)}"
            )
    # env-boundary: a benchmark points at whatever database the operator gives
    # it; there is no suite locator here.
    url = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
    db = Database(url, max_size=4)
    await db.connect()
    set_db(db)
    configure_query_cache(backend=LocMemCache(max_size=1000), default_ttl=300)
    get_query_cache().enabled = True
    try:
        _WARM = await _seed(db)
        control = measure_control(THREADS, seconds)
        curves = tuple(
            _curve(
                name,
                measure_scaling(make, THREADS, seconds, label=name, repeats=repeats),
            )
            for name, make in _SUBJECTS
            if not only or name in only
        )
        _close_loops()
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await db.disconnect()
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        rows=ROWS,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(
        f"query-cache hit bisect — {report.label} "
        f"({report.rows} rows, {report.seconds}s per point)"
    )
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.subject}:")
        for n in report.threads:
            fraction = (
                curve.speedup[n] / report.control_speedup[n] * 100.0
                if report.control_speedup[n]
                else 0.0
            )
            print(
                f"    {n:>2} threads  {curve.hits_per_sec[n]:>13,.0f} hits/s"
                f"  {curve.us_per_hit[n]:>9,.2f} µs/hit  {curve.speedup[n]:.2f}x"
                f"  {fraction:>5.0f}% of control"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"query_cache_hit_bisect_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"query-cache hit bisect — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['subject']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["hits_per_sec"][n], cb["hits_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>13,.0f} → {ob:>13,.0f} hits/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x"
                f" → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="alternating passes per point, median taken",
    )
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    parser.add_argument(
        "--only",
        nargs="*",
        default=[],
        metavar="ARM",
        help="measure only these arms, for a narrow bisection",
    )
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = asyncio.run(
        measure(args.label, args.seconds, args.repeats, tuple(args.only))
    )
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"query_cache_hit_bisect_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
