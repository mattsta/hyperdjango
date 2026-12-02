"""How many round trips does ``hyper setup`` make, in which phase, and what do they cost?

``hyper setup --drop --seed`` is the first thing every end-to-end suite does,
and under a parallel run it is the step that runs out of time: the stack at the
kill is always inside one schema statement, and the database says the server
answered and was waiting on the client. A statement that is slow only when the
host is busy is a statement whose COUNT multiplies whatever each round trip
costs there — so this counts them.

Every call into the native driver is one round trip (a pipeline or a batch is
one too). The script wraps those entry points, runs the real ``cmd_setup``
in-process, and attributes each call to the phase that made it (drop, create,
repair, RBAC groups, seed) and to the kind of statement it was:

    tx          BEGIN / COMMIT / ROLLBACK / SAVEPOINT / RELEASE
    bound       lock_timeout set, read and put back
    catalog     a read of pg_catalog / to_regclass / information_schema
    ddl         CREATE / ALTER / DROP / DO / COMMENT
    other       everything else (the seed's DML, queries)

Alone:

    uv run python scripts/measure_setup_roundtrips.py

Under load — N setups started together, each into its own schema of one
database (the shape the test runner produces, one schema per file):

    uv run python scripts/measure_setup_roundtrips.py --parallel 12

``--app``/``--seed`` pick the service (hyperticket by default); ``--database``
the database (``DATABASE_URL``, else ``postgres:///hd_setup_roundtrips``,
created when missing and never dropped — only the schemas this run made are).
Each worker writes its table as JSON to ``logs/setup_roundtrips/`` and the
driver prints one table per worker plus the totals, and the path of the
combined JSON.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import quote

import hyperdjango.auth.permissions as rbac_permissions
import hyperdjango.migrations as migrations_module
import hyperdjango.models as models_module
from hyperdjango import cli
from hyperdjango.conf import split_search_path
from hyperdjango.database import Database, ensure_database_exists
from hyperdjango.testkit.pgactivity import activity_rows
from hyperdjango.testkit.wirecalls import WireCall, watch_wire_calls

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "logs" / "setup_roundtrips"
DEFAULT_DATABASE = "postgres:///hd_setup_roundtrips"
DEFAULT_APP = "services.hyperticket.app:app"
DEFAULT_SEED = "services.hyperticket.seed:run"
#: The name the worker registers itself under so ``cmd_setup`` can import the
#: seed shim without loading this file a second time.
SELF_MODULE = "measure_setup_roundtrips"

PREINSTALLED_EXTENSIONS: tuple[str, ...] = ("pg_trgm", "btree_gist")
#: How much of a statement names its shape, and how many shapes are reported.
STATEMENT_SHAPE_CHARS = 90
TOP_STATEMENTS = 25
#: How often the driver samples what the workers' backends are doing.
WAIT_SAMPLE_S = 0.1

PHASES: tuple[str, ...] = ("connect", "drop", "create", "repair", "rbac", "seed")
KINDS: tuple[str, ...] = ("tx", "bound", "catalog", "ddl", "other")

_TX_WORDS = ("BEGIN", "COMMIT", "ROLLBACK", "SAVEPOINT", "RELEASE")
_DDL_WORDS = ("CREATE", "ALTER", "DROP", "DO", "COMMENT")
_CATALOG_MARKS = ("pg_catalog", "to_regclass", "information_schema", "pg_class")


def statement_kind(sql: str) -> str:
    """Which of :data:`KINDS` a statement is."""
    text = sql.lstrip()
    head = text[:12].upper()
    if "lock_timeout" in text:
        return "bound"
    if head.startswith(_TX_WORDS):
        return "tx"
    if head.startswith(_DDL_WORDS):
        return "ddl"
    if any(mark in text for mark in _CATALOG_MARKS):
        return "catalog"
    return "other"


@dataclass(slots=True)
class Cell:
    """Round trips of one kind in one phase, and the time spent inside them."""

    calls: int = 0
    seconds: float = 0.0


@dataclass(slots=True)
class PhaseTally:
    """One phase: its cells by statement kind, and its wall time."""

    cells: dict[str, Cell] = field(default_factory=lambda: {k: Cell() for k in KINDS})
    wall_s: float = 0.0
    entries: int = 0

    @property
    def calls(self) -> int:
        return sum(c.calls for c in self.cells.values())


@dataclass(slots=True)
class Tally:
    """Everything one setup did, by phase."""

    phases: dict[str, PhaseTally] = field(
        default_factory=lambda: {p: PhaseTally() for p in PHASES}
    )
    current: str = "connect"
    total_wall_s: float = 0.0
    errors: dict[str, int] = field(default_factory=dict)
    statements: dict[str, int] = field(default_factory=dict)

    def record(self, sql: str, seconds: float) -> None:
        cell = self.phases[self.current].cells[statement_kind(sql)]
        cell.calls += 1
        cell.seconds += seconds
        shape = f"{self.current}: {' '.join(sql.split())[:STATEMENT_SHAPE_CHARS]}"
        self.statements[shape] = self.statements.get(shape, 0) + 1


@dataclass(frozen=True, slots=True)
class WorkerReport:
    """What one worker writes: its schema and its tally as plain numbers."""

    schema: str
    total_wall_s: float
    phases: dict[str, dict[str, dict[str, float]]]
    wall_by_phase: dict[str, float]
    entries_by_phase: dict[str, int]
    errors: dict[str, int]
    #: Every statement shape (phase-prefixed) and its count, most frequent first.
    statements: dict[str, int]

    @property
    def round_trips(self) -> int:
        return sum(
            int(cell["calls"]) for row in self.phases.values() for cell in row.values()
        )


@dataclass(frozen=True, slots=True)
class RunSummary:
    """One driver run: every worker's report and the spread of their wall times."""

    label: str
    parallel: int
    app: str
    elapsed_s: float
    wall_min_s: float
    wall_median_s: float
    wall_max_s: float
    round_trips: int
    #: What the workers' backends were doing, sampled every
    #: :data:`WAIT_SAMPLE_S`: state/wait-event → samples.
    server_waits: dict[str, int]
    failed: list[str]
    workers: list[WorkerReport]


TALLY = Tally()


def _observe(call: WireCall) -> None:
    """Attribute one round trip to the current phase. A refused one still
    cost a round trip; what refused it is part of the answer (a batch that
    fails and is re-run costs twice)."""
    if call.error:
        reason = f"{TALLY.current}: {call.error[:200]}"
        TALLY.errors[reason] = TALLY.errors.get(reason, 0) + 1
    TALLY.record(call.sql, call.seconds)


def _phased[**P, R](phase: str, fn: Callable[P, R]) -> Callable[P, R]:
    """An async ``fn`` whose round trips are attributed to ``phase``."""

    async def wrapped(*args: P.args, **kwargs: P.kwargs) -> R:
        previous = TALLY.current
        TALLY.current = phase
        TALLY.phases[phase].entries += 1
        start = time.perf_counter()
        try:
            return await fn(*args, **kwargs)
        finally:
            TALLY.phases[phase].wall_s += time.perf_counter() - start
            TALLY.current = previous

    return wrapped


def instrument() -> None:
    """Wrap every setup phase so its round trips are attributed to it."""
    models_module.create_table_for_model = _phased(
        "create", models_module.create_table_for_model
    )
    models_module.drop_table_for_model = _phased(
        "drop", models_module.drop_table_for_model
    )
    migrations_module.SchemaRepairer.repair_all = staticmethod(
        _phased("repair", migrations_module.SchemaRepairer.repair_all)
    )
    rbac_permissions.PermissionChecker.ensure_groups = _phased(
        "rbac", rbac_permissions.PermissionChecker.ensure_groups
    )


@dataclass(frozen=True, slots=True)
class SeedShim:
    """The real seed function, run with its round trips attributed to ``seed``."""

    target: str

    async def run(self, db: Database) -> None:
        module_name, _, func_name = self.target.partition(":")
        module = __import__(module_name, fromlist=[func_name or "run"])
        # dynamic-attr: the seed callable is named by a command-line string
        fn = getattr(module, func_name or "run")
        previous = TALLY.current
        TALLY.current = "seed"
        start = time.perf_counter()
        try:
            result = fn(db)
            if asyncio.iscoroutine(result):
                await result
        finally:
            TALLY.phases["seed"].wall_s += time.perf_counter() - start
            TALLY.current = previous


SEED_SHIM: SeedShim | None = None


async def seed_entry(db: Database) -> None:
    """``--seed`` target the worker hands ``cmd_setup``."""
    assert SEED_SHIM is not None
    await SEED_SHIM.run(db)


def schema_url(base: str, schema: str) -> str:
    """``base`` with its search path set to ``schema`` then ``public``."""
    sep = "&" if "?" in base else "?"
    return f"{base}{sep}options=" + quote(f"-csearch_path={schema},public", safe="")


def run_worker(args: argparse.Namespace) -> int:
    global SEED_SHIM
    sys.modules[SELF_MODULE] = sys.modules[__name__]
    if args.seed:
        SEED_SHIM = SeedShim(args.seed)
    instrument()
    go = Path(args.go_file) if args.go_file else None
    if go is not None:
        Path(args.ready_file).write_text("ready")
        while not go.exists():
            time.sleep(0.01)
    start = time.perf_counter()
    with watch_wire_calls(_observe):
        cli.cmd_setup(
            argparse.Namespace(
                app=args.app,
                database=schema_url(args.database, args.schema),
                drop=not args.no_drop,
                seed=f"{SELF_MODULE}:seed_entry" if args.seed else None,
            )
        )
    TALLY.total_wall_s = time.perf_counter() - start
    report = WorkerReport(
        schema=args.schema,
        total_wall_s=TALLY.total_wall_s,
        phases={
            p: {k: {"calls": c.calls, "seconds": c.seconds} for k, c in t.cells.items()}
            for p, t in TALLY.phases.items()
        },
        wall_by_phase={p: t.wall_s for p, t in TALLY.phases.items()},
        entries_by_phase={p: t.entries for p, t in TALLY.phases.items()},
        errors=dict(TALLY.errors),
        statements=dict(sorted(TALLY.statements.items(), key=lambda kv: -kv[1])),
    )
    Path(args.out).write_text(json.dumps(asdict(report), indent=2))
    return 0


def format_report(report: WorkerReport) -> str:
    """One worker's table: per phase, entries (n), then calls and seconds per kind."""
    lines = [
        f"schema {report.schema}: total {report.total_wall_s:.2f}s",
        f"  {'phase':<8}{'n':>5}"
        + "".join(f"{k:>14}" for k in KINDS)
        + f"{'calls':>8}{'wall_s':>9}",
    ]
    for phase in PHASES:
        row = report.phases[phase]
        calls = sum(int(row[k]["calls"]) for k in KINDS)
        wall = report.wall_by_phase[phase]
        if calls == 0 and wall == 0:
            continue
        cells = "".join(
            f"{int(row[k]['calls']):>6} {row[k]['seconds']:>6.2f}s" for k in KINDS
        )
        n = report.entries_by_phase[phase]
        lines.append(f"  {phase:<8}{n:>5}{cells}{calls:>8}{wall:>9.2f}")
    lines.extend(
        f"  refused x{count}: {reason}" for reason, count in report.errors.items()
    )
    return "\n".join(lines)


async def _schemas(url: str, names: list[str], *, create: bool) -> None:
    db = Database(url)
    await db.connect()
    try:
        # The extensions the bundled services need live in the shared schema,
        # as they do in a provisioned database. Left to the workers, the first
        # one's CREATE EXTENSION would put pg_trgm in ITS schema, invisible to
        # the others' search paths, and every other setup would fail on its
        # trigram index instead of being measured.
        if create:
            for extension in PREINSTALLED_EXTENSIONS:
                await db.execute(
                    f"CREATE EXTENSION IF NOT EXISTS {extension} SCHEMA public"
                )
        for name in names:
            await db.execute(f'DROP SCHEMA IF EXISTS "{name}" CASCADE')
            if create:
                await db.execute(f'CREATE SCHEMA "{name}"')
    finally:
        await db.disconnect()


_WAITS = (
    "SELECT coalesce(state, '-') || ' ' || coalesce(wait_event_type, 'CPU') || ':'"
    " || coalesce(wait_event, '-')"
    " || CASE WHEN state = 'active' THEN ' | '"
    " || left(regexp_replace(query, '\\s+', ' ', 'g'), 28) ELSE '' END AS label"
    " FROM pg_stat_activity"
    " WHERE datname = current_database() AND pid <> pg_backend_pid()"
    " AND backend_type = 'client backend'"
)


async def _sample_waits(
    url: str, procs: list[subprocess.Popen[bytes]]
) -> dict[str, int]:
    """Where the server time goes: every backend in the database, sampled
    until every worker has exited. ``active CPU:-`` is a backend running;
    ``idle Client:ClientRead`` one waiting for its client to send."""
    db = Database(url)
    await db.connect()
    samples: dict[str, int] = {}
    try:
        while any(p.poll() is None for p in procs):
            for row in await activity_rows(db, _WAITS):
                label = str(row["label"])
                samples[label] = samples.get(label, 0) + 1
            await asyncio.sleep(WAIT_SAMPLE_S)
    finally:
        await db.disconnect()
    return dict(sorted(samples.items(), key=lambda kv: -kv[1]))


def run_once(args: argparse.Namespace, label: str, source: str) -> RunSummary:
    """One set of ``--parallel`` setups started together; ``source`` is an
    alternative ``hyperdjango`` package directory to import instead (empty for
    this checkout)."""
    base = split_search_path(args.database).url
    names = [f"setup_rt_{os.getpid()}_{i}" for i in range(args.parallel)]
    asyncio.run(_schemas(base, names, create=True))
    go = OUT_DIR / f"{label}.go"
    go.unlink(missing_ok=True)
    # The environment the test runner gives a file: debug mode, so a service
    # whose signing keys are derived at import runs without a deployment secret.
    env = dict(os.environ)
    env.setdefault("HYPER_DEBUG", "1")
    if source:
        env["PYTHONPATH"] = source
    procs: list[tuple[str, Path, Path, subprocess.Popen[bytes]]] = []
    for name in names:
        out = OUT_DIR / f"{label}_{name}.json"
        ready = OUT_DIR / f"{label}_{name}.ready"
        ready.unlink(missing_ok=True)
        log = OUT_DIR / f"{label}_{name}.log"
        argv = [
            sys.executable,
            str(Path(__file__).resolve()),
            "--worker",
            "--schema",
            name,
            "--database",
            base,
            "--app",
            args.app,
            "--seed",
            args.seed,
            "--out",
            str(out),
            "--go-file",
            str(go),
            "--ready-file",
            str(ready),
        ]
        if args.no_drop:
            argv.append("--no-drop")
        with log.open("wb") as fh:
            procs.append(
                (
                    name,
                    out,
                    ready,
                    subprocess.Popen(
                        argv,
                        cwd=ROOT,
                        # The app's own pool (its seed runs the app's
                        # lifespan) reads the schema from DATABASE_URL, as it
                        # does under the runner.
                        env={**env, "DATABASE_URL": schema_url(base, name)},
                        stdout=fh,
                        stderr=subprocess.STDOUT,
                    ),
                )
            )
    while not all(r.exists() or p.poll() is not None for _, _, r, p in procs):
        time.sleep(0.05)
    started = time.perf_counter()
    go.write_text("go")
    waits = asyncio.run(_sample_waits(base, [p for _, _, _, p in procs]))
    failed = [n for n, _, _, p in procs if p.wait() != 0]
    elapsed = time.perf_counter() - started
    go.unlink(missing_ok=True)
    reports: list[WorkerReport] = []
    for _name, out, ready, _proc in procs:
        ready.unlink(missing_ok=True)
        if out.exists():
            reports.append(WorkerReport(**json.loads(out.read_text())))
    asyncio.run(_schemas(base, names, create=False))
    for report in reports:
        print(format_report(report))
    if reports:
        print("  most repeated statements (first worker):")
        for shape, count in list(reports[0].statements.items())[:TOP_STATEMENTS]:
            print(f"    {count:>5}  {shape}")
    walls = sorted(r.total_wall_s for r in reports)
    summary = RunSummary(
        label=label,
        parallel=args.parallel,
        app=args.app,
        elapsed_s=elapsed,
        wall_min_s=walls[0] if walls else 0.0,
        wall_median_s=walls[len(walls) // 2] if walls else 0.0,
        wall_max_s=walls[-1] if walls else 0.0,
        round_trips=reports[0].round_trips if reports else 0,
        server_waits=waits,
        failed=failed,
        workers=reports,
    )
    (OUT_DIR / f"{label}.json").write_text(json.dumps(asdict(summary), indent=2))
    print(f"\n{label}: {summary_line(summary)}")
    total_samples = sum(waits.values()) or 1
    print("  server backends, sampled:")
    for state, count in list(waits.items())[:TOP_STATEMENTS]:
        print(f"    {100 * count / total_samples:5.1f}%  {state}")
    if failed:
        print(
            f"FAILED workers (see {OUT_DIR}/{label}_<schema>.log): {', '.join(failed)}"
        )
    return summary


def summary_line(summary: RunSummary) -> str:
    return (
        f"{len(summary.workers)}/{summary.parallel} setups, {summary.round_trips} "
        f"round trips each; wall min {summary.wall_min_s:.2f}s median "
        f"{summary.wall_median_s:.2f}s max {summary.wall_max_s:.2f}s; all done in "
        f"{summary.elapsed_s:.2f}s"
    )


def run_driver(args: argparse.Namespace) -> int:
    """Run the setups; with ``--baseline-source``, alternate baseline and this
    checkout ``--rounds`` times so both see the same host."""
    asyncio.run(ensure_database_exists(split_search_path(args.database).url))
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    label = args.label or f"p{args.parallel}"
    runs: list[RunSummary] = []
    for round_no in range(args.rounds):
        if args.baseline_source:
            runs.append(
                run_once(args, f"{label}_base_{round_no}", args.baseline_source)
            )
        runs.append(run_once(args, f"{label}_{round_no}", ""))
    print("\nsummary:")
    for summary in runs:
        print(f"  {summary.label}: {summary_line(summary)}")
    print(f"→ {OUT_DIR}/{label}_*.json")
    return 1 if any(s.failed for s in runs) else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", default=DEFAULT_APP)
    parser.add_argument("--seed", default=DEFAULT_SEED)
    parser.add_argument(
        "--database", default=os.environ.get("DATABASE_URL") or DEFAULT_DATABASE
    )
    parser.add_argument("--parallel", type=int, default=1)
    parser.add_argument("--label", default="")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument(
        "--baseline-source",
        default="",
        help="a directory holding another hyperdjango package (e.g. `git archive "
        "<rev> hyperdjango` plus the built extension and this checkout's "
        "testkit/wirecalls.py, which the worker counts with) to alternate with",
    )
    parser.add_argument("--no-drop", action="store_true")
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--schema", default="")
    parser.add_argument("--out", default="")
    parser.add_argument("--go-file", default="")
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args()
    return run_worker(args) if args.worker else run_driver(args)


if __name__ == "__main__":
    sys.exit(main())
