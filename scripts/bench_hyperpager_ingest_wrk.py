"""HyperPager ingest wrk benchmark — the path an alert takes to a page (B11).

Two shapes of load on POST /v2/enqueue through the real Zig HTTP server:

* ``ingest_distinct`` — every request a NEW alert (no dedup_key: the server
  mints one), so each one runs the whole path the I10 budget is about: the
  event row, the alert fold, a new incident, its escalation run, level 1's
  page rows, its deadline — one transaction, answered 202 only after commit;
* ``ingest_storm`` — every request the same key (one alert, the key lock,
  then the compaction path once its history is full) — a flapping monitor;
* ``health`` — no database, the server's floor.

The ingest ceiling (row B14) is raised for the run; the integration key is
minted once the server listens (post-start hook). All the machinery is
``scripts/_wrk_bench.py``. Output:
logs/bench_hyperpager_ingest_c<N>_wrk.{json,txt}.

wrk's latency is the HTTP answer, commit included. I10 itself is read back
from the database once the run ends: every page an intake wrote carries how
long that intake had run when it wrote it (``Page.intake_us``, the number the
doctor's SLO reading uses), so the I10 percentiles are the server's own
clock, not the client's. They and the host's load average before and after
are written to logs/bench_hyperpager_ingest_c<N>_i10.json — a reading on a
loaded host is recorded as one, with its load beside it.

Run: uv run python scripts/bench_hyperpager_ingest_wrk.py [--connections N]
"""

import argparse
import asyncio
import json
import os
import secrets
from dataclasses import asdict, dataclass
from pathlib import Path

from _wrk_bench import (
    ProfileRequest,
    WrkBenchmark,
    WrkConfig,
    WrkTarget,
    profile_wrk_target,
    run_wrk_benchmark,
)
from e2e_helper import SEED_PASSWORD, Session

from hyperdjango.database import Database
from hyperdjango.services_runner import app_database_url
from hyperdjango.testkit.reads import field, objs
from hyperdjango.types import JSONObject

PORT = 18805
LOGS = Path(__file__).resolve().parent.parent / "logs"

#: The intake-written pages' I10, in one statement: each incident's first page
#: (an intake writes its level's pages one after another; the first is I10).
_I10_SQL = """
SELECT count(*) AS n,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY us) AS p50,
       percentile_cont(0.99) WITHIN GROUP (ORDER BY us) AS p99,
       percentile_cont(0.999) WITHIN GROUP (ORDER BY us) AS p999,
       max(us) AS worst
FROM (SELECT min(intake_us) AS us FROM hp_pages
      WHERE intake_us IS NOT NULL GROUP BY incident_id) AS first_pages
"""


@dataclass(frozen=True, slots=True)
class I10Reading:
    """I10 as the intakes measured it, with the host's load around the run."""

    connections: int
    intakes: int
    p50_ms: float
    p99_ms: float
    p999_ms: float
    worst_ms: float
    load_before: tuple[float, float, float]
    load_after: tuple[float, float, float]
    cores: int


async def _read_i10() -> tuple[int, float, float, float, float]:
    db = Database(app_database_url("hyperpager"), max_size=2)
    await db.connect()
    try:
        row = await db.query_one(_I10_SQL)
    finally:
        await db.disconnect()
    assert row is not None
    n = row["n"]
    assert isinstance(n, int)
    ms: list[float] = []
    for column in ("p50", "p99", "p999", "worst"):
        value = row[column]
        assert isinstance(value, (int, float)), f"{column}: {value!r}"
        ms.append(float(value) / 1000.0)
    return n, ms[0], ms[1], ms[2], ms[3]


_TARGETS: list[WrkTarget] = [
    WrkTarget(
        "ingest_distinct",
        "/v2/enqueue",
        "POST /v2/enqueue (new alert → incident → run → page)",
        method="POST",
    ),
    WrkTarget(
        "ingest_storm",
        "/v2/enqueue",
        "POST /v2/enqueue (one key: lock, then compaction)",
        method="POST",
    ),
    WrkTarget("health", "/health", "GET /health (no DB baseline)"),
]


def _event(routing_key: str, *, dedup_key: str | None) -> str:
    body: JSONObject = {
        "routing_key": routing_key,
        "event_action": "trigger",
        "payload": {
            "summary": "p99 over budget",
            "source": "bench",
            "severity": "error",
        },
    }
    if dedup_key is not None:
        body["dedup_key"] = dedup_key
    return json.dumps(body)


def _with_key(base: str, targets: list[WrkTarget]) -> list[WrkTarget]:
    """Sign in as the seeded lead, mint an integration key, and put it in the
    ingest bodies."""
    lead = Session(base)
    lead.get("/login")
    lead.post("/login", {"username": "maya", "password": SEED_PASSWORD}).expect(200)
    services = objs(
        lead.get("/api/services", {"x-org-id": "acme"}).expect(200), "results"
    )
    service = field(services[0], "id", int)
    key = field(
        lead.post(
            f"/api/services/{service}/keys",
            {"name": "bench"},
            headers={"x-org-id": "acme"},
        ).expect(201),
        "key",
        str,
    )
    shaped: list[WrkTarget] = []
    for target in targets:
        if target.slug == "ingest_distinct":
            body = _event(key, dedup_key=None)
        elif target.slug == "ingest_storm":
            body = _event(key, dedup_key="bench-storm")
        else:
            shaped.append(target)
            continue
        # A bench of refusals measures nothing: one request first, which must
        # be accepted, or the run stops and says what the server answered.
        probe = Session(base).post(target.path, json.loads(body))
        if probe.status != 202:
            raise SystemExit(
                f"{target.slug}: the probe was answered {probe.status}: {probe.body[:300]}"
            )
        shaped.append(
            WrkTarget(
                slug=target.slug,
                path=target.path,
                label=target.label,
                method=target.method,
                body=body,
                headers=(("content-type", "application/json"),),
            )
        )
    return shaped


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--connections",
        type=int,
        default=20,
        help="wrk connections (low enough that latency is the server's, not "
        "wrk's queue: the report says when it is not)",
    )
    parser.add_argument(
        "--profile",
        default="",
        metavar="LABEL",
        help="instead of benchmarking, sample the server with Tachyon under "
        "--target's load: logs/profiles/LABEL.{bin,html,pstats}",
    )
    parser.add_argument("--target", default="ingest_distinct")
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--baseline", default="", metavar="LABEL")
    args = parser.parse_args()
    # The server inherits these: the bench measures the path, not the
    # ceiling; the seed's accounts get the password the hook signs in with.
    os.environ["HYPERPAGER_INGEST_CEILING_PER_MINUTE"] = "100000000"
    os.environ["HYPERPAGER_RATE_LIMIT_TEAM"] = "100000000"
    os.environ["HYPERPAGER_RATE_LIMIT_FREE"] = "100000000"
    os.environ["HYPER_SEED_PASSWORD"] = SEED_PASSWORD
    # One secret for setup, seed and server alike (a bench run's own).
    os.environ.setdefault("HYPER_SECRET_KEY", secrets.token_urlsafe(48))
    benchmark = WrkBenchmark(
        name="HyperPager ingest",
        app_spec="services.hyperpager.app:app",
        port=PORT,
        targets=_TARGETS,
        setup_args=["--drop", "--yes", "--seed", "services.hyperpager.seed:run"],
        output_slug=f"hyperpager_ingest_c{args.connections}",
        post_start_hook=_with_key,
        config=WrkConfig(
            threads=min(4, args.connections), connections=args.connections
        ),
    )
    if args.profile:
        profile_wrk_target(
            benchmark,
            ProfileRequest(
                slug=args.target,
                label=args.profile,
                seconds=args.seconds,
                baseline=args.baseline,
            ),
        )
        return
    load_before = os.getloadavg()
    run_wrk_benchmark(benchmark)
    load_after = os.getloadavg()
    n, p50, p99, p999, worst = asyncio.run(_read_i10())
    reading = I10Reading(
        connections=args.connections,
        intakes=n,
        p50_ms=round(p50, 3),
        p99_ms=round(p99, 3),
        p999_ms=round(p999, 3),
        worst_ms=round(worst, 3),
        load_before=load_before,
        load_after=load_after,
        cores=os.cpu_count() or 0,
    )
    out = LOGS / f"bench_hyperpager_ingest_c{args.connections}_i10.json"
    out.write_text(json.dumps(asdict(reading), indent=2) + "\n")
    print(
        f"I10 (Page.intake_us, {n} paging intakes): p50 {p50:.2f} ms, "
        f"p99 {p99:.2f} ms, p99.9 {p999:.2f} ms, worst {worst:.2f} ms; "
        f"load {load_before[0]:.2f} -> {load_after[0]:.2f} on "
        f"{reading.cores} cores\n→ {out}"
    )


if __name__ == "__main__":
    main()
