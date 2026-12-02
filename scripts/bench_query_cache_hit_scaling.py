"""Thread scaling of a query-cache HIT, at two row counts.

A hit hands every caller the same cached list of the same model instances —
that is the contract, and ``hyperdjango/query_cache.py`` states it — so every
thread reads and reference-counts the SAME objects, and on the free-threaded
build shared reference counts are what stops a path scaling. The alternative of
storing raw records and hydrating a fresh list per hit was measured and
rejected at 86/92/89 per cent of throughput across one, eight and twenty-four
threads; so was copying the list without copying the rows, at 19 per cent on
one thread and 39 on twenty-four.

Two row counts, because together they answer whether the cost is per hit or per
row. It is per hit: the ten-row shape scales the same as the hundred-row one.
``bench_query_cache_hit_bisect.py`` takes a single hit apart step by step and
is where those two rejected numbers were measured.

Every thread drives its own event loop and awaits a batch of hits per
operation, so loop start-up is amortised the same way on both sides of a
comparison. The cache backend is the platform's ``LocMemCache``, as shipped.
Needs a PostgreSQL database (``DATABASE_URL``; default
``postgres://localhost/hyperdjango_bench``) only to seed the rows once.

Usage:
    uv run python scripts/bench_query_cache_hit_scaling.py --label next
    uv run python scripts/bench_query_cache_hit_scaling.py --compare base next

Writes ``logs/query_cache_hit_scaling_<label>.json``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.cache import LocMemCache  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query_cache import configure_query_cache, get_query_cache  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)
ROW_SHAPES: tuple[int, ...] = (10, 100)
BATCH = 32
TABLE = "bench_query_cache_hit_scaling"

CREATE = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    id integer PRIMARY KEY,
    title varchar(80) NOT NULL,
    body text NOT NULL,
    score integer NOT NULL,
    ratio double precision NOT NULL,
    flag boolean NOT NULL
)"""


class BenchRow(Model):
    class Meta:
        table = TABLE
        cache_ttl_seconds = 300

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    body: str = Field(max_length=400)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)


@dataclass(frozen=True, slots=True)
class RowsCurve:
    rows: int
    hits_per_sec: dict[int, float]
    us_per_hit: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[RowsCurve, ...]


async def _seed(db: Database, rows: int) -> None:
    await db.execute(f"TRUNCATE {TABLE}")
    body = "x" * 200
    for i in range(rows):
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
    await get_query_cache().invalidate_all()
    # One warm read populates the entry every thread will then hit.
    await BenchRow.objects.filter(score__gte=0).order_by("id").all()


def _make_work(_index: int):
    loop = asyncio.new_event_loop()

    async def batch() -> None:
        for _ in range(BATCH):
            await BenchRow.objects.filter(score__gte=0).order_by("id").all()

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def _curve(rows: int, result: ScalingResult) -> RowsCurve:
    hits = {p.threads: p.ops_per_sec * BATCH for p in result.points}
    return RowsCurve(
        rows=rows,
        hits_per_sec=hits,
        us_per_hit={n: (n / v) * 1e6 for n, v in hits.items()},
        speedup={n: result.speedup_at(n) for n in hits},
    )


async def measure(label: str, seconds: float) -> ScalingReport:
    # env-boundary: a benchmark points at whatever database the operator gives
    # it; there is no suite locator here.
    url = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
    db = Database(url, max_size=4)
    await db.connect()
    set_db(db)
    configure_query_cache(backend=LocMemCache(max_size=1000), default_ttl=300)
    get_query_cache().enabled = True
    curves: list[RowsCurve] = []
    try:
        await db.execute(CREATE)
        control = measure_control(THREADS, seconds)
        for rows in ROW_SHAPES:
            await _seed(db, rows)
            result = measure_scaling(_make_work, THREADS, seconds, label=f"{rows} rows")
            curves.append(_curve(rows, result))
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    finally:
        await db.disconnect()
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=tuple(curves),
    )


def _print(report: ScalingReport) -> None:
    print(f"query cache hit scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.rows} rows:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.hits_per_sec[n]:>12,.0f} hits/s"
                f"  {curve.us_per_hit[n]:>8,.1f} µs/hit  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"query_cache_hit_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"query cache hit scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['rows']} rows:")
        for n in map(str, a["threads"]):
            oa, ob = ca["hits_per_sec"][n], cb["hits_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>12,.0f} → {ob:>12,.0f} hits/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = asyncio.run(measure(args.label, args.seconds))
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"query_cache_hit_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
