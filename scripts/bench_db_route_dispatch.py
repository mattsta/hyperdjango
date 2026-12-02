"""Wire-speed A/B of a native auto-CRUD route against the same row served
through the Python middleware chain.

``app.add_db_route(...)`` registers a route the Zig server answers entirely in
native code: HTTP parse, radix-trie match, PostgreSQL wire query, JSON
serialisation, socket write, with no Python on the path and therefore no
middleware. That is also why such a route carries no CORS headers and offers a
browser no preflight entry point.

The decision this measures is whether the platform can afford to dispatch those
routes through the middleware chain like every other route. The chain twin here
does the least a framework route can do for the same row — one ``db.query_json``
against the same table and primary key, returning the bytes it produced — with
exactly the middleware the CORS fix would require (``CORSMiddleware`` alone), so
the number reported is the SMALLEST cost routing through the chain could ever
have. If that cost is under ten percent, the native path is not worth a second
CORS implementation; above it, the native path has to carry the policy itself.

Both endpoints are hit with an ``Origin`` header, because that is the request
shape the question is about.

Runs A/B/A/B rather than all of A then all of B: a machine under variable load
drifts over the length of a run, and alternating puts that drift into the spread
of each series instead of into the difference between them. A difference smaller
than the combined spread is not a difference.

Both series run against ONE server process. They did not always: the native
auto-CRUD responder used to read the row it was going to send and stop, leaving
the result's trailing ReadyForQuery unread and the thread's connection wedged in
`.query` forever, so every Python ORM query in that process failed afterwards
with "Query failed" and no PostgreSQL error behind it. Measuring the chain in a
process that had already served native traffic measured error responses, not the
chain, and the workaround was a fresh process per scored run. The responder now
drains what it stops reading, so the two endpoints can be measured where they
would actually be deployed — in the same process, against the same pool.

Not part of the test suite — this is a measurement tool. It needs a database it
may create a table in:

    createdb hd_bench_dbroute
    DATABASE_URL=postgres://localhost/hd_bench_dbroute \\
        uv run python scripts/bench_db_route_dispatch.py
"""

from __future__ import annotations

import json
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _wrk_bench import (  # noqa: E402
    WrkConfig,
    WrkTarget,
    _write_wrk_script,
    run_wrk,
)
from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango.testkit import isolated_database_url  # noqa: E402
from hyperdjango.testkit.e2e import AppRunner, http_get  # noqa: E402

LOGS = Path(__file__).resolve().parent.parent / "logs"
PORT = TEST_PORTS["bench_db_route_dispatch"]
APP_SPEC = "scripts.bench_db_route_dispatch:app"
ROUNDS = 3
ORIGIN = "https://app.example.com"
TABLE = "bdr_items"


# ── The app under measurement ────────────────────────────────────────────────
# Imported by the AppRunner subprocess, so it is built at module scope.

from hyperdjango import HyperApp, Response  # noqa: E402
from hyperdjango.database import get_db  # noqa: E402
from hyperdjango.standalone_middleware import CORSMiddleware  # noqa: E402

DB_URL = isolated_database_url()

app = HyperApp(title="db-route-dispatch-bench", database=DB_URL)
# The middleware the CORS fix would require, and nothing else: the chain twin
# is measured at its cheapest.
app.use(CORSMiddleware(origins=[ORIGIN]))


@app.on_startup
async def _seed() -> None:
    db = get_db()
    await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
    await db.execute(f"CREATE TABLE {TABLE} (id int primary key, label text, qty int)")
    await db.execute(
        f"INSERT INTO {TABLE} (id, label, qty) VALUES ($1, $2, $3)", 1, "widget", 7
    )


# Native: answered in Zig, never entering Python.
app.add_db_route(
    "GET", "/native/{id}", table=TABLE, op="select_one", pk_column="id", pk_param="id"
)


@app.get("/chain/{id}")
async def chain_row(request, id: int):
    """The same row, fetched the cheapest way a framework route can."""
    rows = await get_db().query_json(f"SELECT * FROM {TABLE} WHERE id = $1", id)
    return Response(body=rows, content_type="application/json")


# ── Measurement ──────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Series:
    """Every round's throughput for one endpoint, and what they add up to."""

    label: str
    path: str
    slug: str
    rps: list[float] = field(default_factory=list)

    @property
    def median(self) -> float:
        return statistics.median(self.rps) if self.rps else 0.0

    @property
    def spread_pct(self) -> float:
        """Half the peak-to-trough range, as a percentage of the median."""
        if not self.rps or self.median == 0.0:
            return 0.0
        return (max(self.rps) - min(self.rps)) / self.median * 100 / 2

    def to_dict(self) -> dict[str, object]:
        return {
            "label": self.label,
            "path": self.path,
            "slug": self.slug,
            "median_rps": round(self.median, 1),
            "per_round_rps": [round(v, 1) for v in self.rps],
            "spread_pct": round(self.spread_pct, 2),
        }


@dataclass(slots=True)
class Comparison:
    """The native series against its middleware-chain twin."""

    name: str
    native: Series
    chain: Series

    @property
    def chain_cost_pct(self) -> float:
        """What the chain costs, as a percentage of the native throughput."""
        if self.native.median == 0.0:
            return 0.0
        return (self.native.median - self.chain.median) / self.native.median * 100

    @property
    def inside_spread(self) -> bool:
        """Whether the difference is smaller than the noise it sits in."""
        return (
            abs(self.chain_cost_pct) <= self.native.spread_pct + self.chain.spread_pct
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "native": self.native.to_dict(),
            "chain": self.chain.to_dict(),
            "chain_cost_pct": round(self.chain_cost_pct, 2),
            "inside_spread": self.inside_spread,
        }


def _score_one(
    runner: AppRunner, series: Series, script: Path, config: WrkConfig
) -> None:
    """One scored wrk run."""
    sample = run_wrk(runner.url(series.path), config, script)
    # A throughput number is only worth reading if the endpoint was still
    # answering correctly while it was measured: an endpoint failing fast
    # posts a bigger number than one doing the work.
    after = http_get(runner.url(series.path), headers={"Origin": ORIGIN})
    if after.status != 200 or '"label"' not in after.body:
        raise RuntimeError(
            f"{series.path} answered {after.status} {after.body[:200]!r} "
            "after its scored run — the number above measures failures"
        )
    series.rps.append(sample.rps)
    print(f"    {series.label:<24} {sample.rps:>10,.0f} rps")


def measure(config: WrkConfig) -> Comparison:
    native = Series("native  /native/1", "/native/1", "dbroute_native")
    chain = Series("chain   /chain/1", "/chain/1", "dbroute_chain")

    # wrk sends a header only through a Lua script, and an Origin header is the
    # request shape the whole question is about.
    scripts = {
        s.slug: _write_wrk_script(
            WrkTarget(
                slug=s.slug,
                path=s.path,
                label=s.label,
                headers=(("Origin", ORIGIN),),
            )
        )
        for s in (native, chain)
    }

    runner = AppRunner(module_app=APP_SPEC, port=PORT, env={"DATABASE_URL": DB_URL})
    runner.start()
    try:
        # Warm both before scoring either: first-touch costs (thread-local event
        # loops, prepared statements, the native row cache) belong to nobody's
        # series, and warming both up front means neither pays the other's.
        for s in (native, chain):
            run_wrk(runner.url(s.path), config, scripts[s.slug])
        for round_index in range(ROUNDS):
            print(f"\n  round {round_index + 1} of {ROUNDS}")
            for s in (native, chain):
                _score_one(runner, s, scripts[s.slug], config)
    finally:
        runner.stop()

    return Comparison("one row by primary key", native, chain)


def report(cmp_: Comparison, config: WrkConfig) -> None:
    LOGS.mkdir(parents=True, exist_ok=True)

    lines = [
        "=" * 78,
        "  Auto-CRUD dispatch: native Zig responder vs Python middleware chain",
        f"  wrk -t{config.threads} -c{config.connections} -d{config.duration}, "
        f"{ROUNDS} alternating rounds, Origin: {ORIGIN}",
        "=" * 78,
        "",
        cmp_.name,
    ]
    for s in (cmp_.native, cmp_.chain):
        lines.append(
            f"  {s.label:<24} median {s.median:>10,.0f} rps  "
            f"spread ±{s.spread_pct:.1f}%  "
            f"rounds {[f'{v:,.0f}' for v in s.rps]}"
        )
    verdict = "INSIDE the spread" if cmp_.inside_spread else "outside the spread"
    lines.append(
        f"  the chain costs {cmp_.chain_cost_pct:+.1f}% of native throughput "
        f"— {verdict}"
    )
    lines.append("")

    text = "\n".join(lines)
    print("\n" + text)

    (LOGS / "bench_db_route_dispatch.txt").write_text(text)
    (LOGS / "bench_db_route_dispatch.json").write_text(
        json.dumps(
            {
                "wrk_threads": config.threads,
                "wrk_connections": config.connections,
                "wrk_duration": config.duration,
                "rounds": ROUNDS,
                "origin": ORIGIN,
                "comparison": cmp_.to_dict(),
            },
            indent=2,
        )
    )
    print(f"  JSON: {LOGS / 'bench_db_route_dispatch.json'}")
    print(f"  TXT:  {LOGS / 'bench_db_route_dispatch.txt'}")


def main() -> int:
    config = WrkConfig(duration="6s", threads=4, connections=32)
    report(measure(config), config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
