"""What a ``DROP DATABASE`` costs the rest of the server, against a schema reset.

Every ``DROP DATABASE`` makes PostgreSQL take an immediate checkpoint — the
checkpointer flushes every dirty buffer of the WHOLE server before the drop
can forget the database's pending sync requests — and a second drop issued
while the first is in flight waits for its own. The test runner used to drop
its run database (and every whole-database target) at the end of every run, so
several targeted runs ending together stacked those checkpoints and every file
still running on the server stalled behind them. The alternative the runner
now uses is to keep the databases and reset them by dropping their SCHEMAS,
which unlinks relation files at the next ordinary checkpoint and forces none.

This script measures both, under a background writer standing in for the files
of other runs still going:

* ``drop_alone``      one ``DROP DATABASE`` of a database with tables in it;
* ``drop_concurrent`` N drops issued at once (N runs ending together);
* ``reset_alone``     one database reset by dropping its schemas;
* ``reset_concurrent`` N resets at once.

For each it reports the wall time, how many checkpoints the server was asked
for (``pg_stat_checkpointer.num_requested``), the longest a drop was seen
waiting in ``IPC:CheckpointStart``/``CheckpointDone`` (sampled from
``pg_stat_activity`` every 50 ms), and the latency a bystander session saw for
a one-row committed INSERT while the operation ran — the cost every other file
on the server pays.

Every database it makes carries this process's pid (``hd_x_dropbench_*``), so
``hyper-test --prune-dbs`` reclaims anything a killed run leaves behind.

Run: uv run python scripts/bench_drop_database_checkpoint.py [--n 6]
Writes logs/bench_drop_database_checkpoint.json and prints a table.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from hyperdjango.testkit.dbrelease import drop_now
from hyperdjango.testkit.naming import unique_db_name

LOGS = Path(__file__).resolve().parent.parent / "logs"
PSQL_TIMEOUT_S = 300.0
#: Schemas and tables per database: the shape of a targeted run's database.
SCHEMAS = 40
TABLES_PER_SCHEMA = 5
ROWS_PER_TABLE = 2000
#: Rows the dirtier writes before each scenario (about 50 MB of dirty buffers),
#: so the checkpoint a drop forces has real work to do, as it does mid-suite.
BALLAST_ROWS = 100_000
SAMPLE_S = 0.05


def psql(db: str, sql: str) -> str:
    """Run ``sql`` in ``db`` through psql and return its unaligned output."""
    done = subprocess.run(
        ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", db],
        input=sql,
        capture_output=True,
        text=True,
        timeout=PSQL_TIMEOUT_S,
        check=False,
    )
    if done.returncode != 0:
        raise RuntimeError(f"psql {db}: {done.stderr.strip()}")
    return done.stdout.strip()


def createdb(name: str) -> None:
    subprocess.run(
        ["createdb", "--strategy=wal_log", name],
        capture_output=True,
        timeout=PSQL_TIMEOUT_S,
        check=True,
    )


def populate(db: str) -> None:
    """Give ``db`` the shape a run leaves: a schema per file, tables in each."""
    parts: list[str] = []
    for s in range(SCHEMAS):
        parts.append(f"CREATE SCHEMA s{s};")
        for t in range(TABLES_PER_SCHEMA):
            parts.append(
                f"CREATE TABLE s{s}.t{t} (id bigserial primary key, v text);"
                f"INSERT INTO s{s}.t{t} (v) SELECT repeat('x', 100) "
                f"FROM generate_series(1, {ROWS_PER_TABLE});"
            )
    psql(db, "\n".join(parts))


def drop(db: str) -> None:
    """Drop ``db`` the way the runner's teardown did."""
    if not drop_now(db, force=True, timeout_seconds=PSQL_TIMEOUT_S):
        raise RuntimeError(f"dropping {db} failed")


def reset(db: str) -> None:
    """Drop every schema in ``db`` — the reset a leased run database gets."""
    names = psql(
        db,
        "SELECT nspname FROM pg_namespace WHERE nspname NOT LIKE 'pg\\_%' "
        "AND nspname <> 'information_schema' AND nspname <> 'public';",
    ).split()
    psql(db, "".join(f"DROP SCHEMA {n} CASCADE;\n" for n in names))


@dataclass(frozen=True, slots=True)
class CheckpointStats:
    requested: int
    write_ms: float
    sync_ms: float
    buffers_written: int


def checkpoint_stats() -> CheckpointStats:
    row = psql(
        "postgres",
        "SELECT num_requested, write_time, sync_time, buffers_written "
        "FROM pg_stat_checkpointer;",
    ).split("|")
    return CheckpointStats(int(row[0]), float(row[1]), float(row[2]), int(row[3]))


@dataclass(slots=True)
class Watch:
    """Samplers that run while one scenario's operation is in flight."""

    probe_db: str
    stop: threading.Event = field(default_factory=threading.Event)
    probe_ms: list[float] = field(default_factory=list)
    max_checkpoint_wait_s: float = 0.0
    max_waiting_drops: int = 0
    threads: list[threading.Thread] = field(default_factory=list)

    def _probe(self) -> None:
        # One long-lived psql, fed one INSERT at a time, timed by psql itself
        # so process start-up never enters the number.
        proc = subprocess.Popen(
            ["psql", "-X", "-q", "-At", "-d", self.probe_db],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write("\\timing on\n")
        while not self.stop.is_set():
            proc.stdin.write("INSERT INTO probe (v) VALUES (1);\n")
            proc.stdin.flush()
            while True:
                line = proc.stdout.readline()
                if not line or line.startswith("Time:"):
                    break
            if line.startswith("Time:"):
                self.probe_ms.append(float(line.split()[1]))
            time.sleep(0.01)
        proc.stdin.close()
        proc.wait(timeout=PSQL_TIMEOUT_S)

    def _activity(self) -> None:
        while not self.stop.is_set():
            out = psql(
                "postgres",
                "SELECT count(*), coalesce(max(extract(epoch FROM now() - "
                "query_start)), 0) FROM pg_stat_activity WHERE query ILIKE "
                "'DROP DATABASE%' AND wait_event IN "
                "('CheckpointStart', 'CheckpointDone');",
            ).split("|")
            self.max_waiting_drops = max(self.max_waiting_drops, int(out[0]))
            self.max_checkpoint_wait_s = max(self.max_checkpoint_wait_s, float(out[1]))
            time.sleep(SAMPLE_S)

    def _writer(self) -> None:
        # Other runs' files keep writing while the operation runs.
        while not self.stop.is_set():
            psql(
                self.probe_db,
                "INSERT INTO load (v) SELECT repeat('y', 200) "
                "FROM generate_series(1, 5000);",
            )

    def start(self) -> None:
        for target in (self._probe, self._activity, self._writer):
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            self.threads.append(thread)

    def finish(self) -> None:
        self.stop.set()
        for thread in self.threads:
            thread.join(timeout=PSQL_TIMEOUT_S)


@dataclass(frozen=True, slots=True)
class ScenarioResult:
    name: str
    operations: int
    wall_s: float
    checkpoints_requested: int
    checkpoint_write_ms: float
    checkpoint_sync_ms: float
    max_drop_checkpoint_wait_s: float
    max_drops_waiting_on_checkpoint: int
    probe_samples: int
    probe_p50_ms: float
    probe_p99_ms: float
    probe_max_ms: float


def run_scenario(
    name: str, probe_db: str, targets: list[str], op: Callable[[str], None]
) -> ScenarioResult:
    psql(
        probe_db,
        "TRUNCATE ballast; INSERT INTO ballast (v) SELECT repeat('z', 500) "
        f"FROM generate_series(1, {BALLAST_ROWS});",
    )
    watch = Watch(probe_db)
    watch.start()
    time.sleep(0.5)  # a baseline of bystander samples before the operation
    before = checkpoint_stats()
    started = time.perf_counter()
    threads = [threading.Thread(target=op, args=(t,)) for t in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    wall = time.perf_counter() - started
    after = checkpoint_stats()
    watch.finish()
    samples = sorted(watch.probe_ms) or [0.0]
    return ScenarioResult(
        name=name,
        operations=len(targets),
        wall_s=round(wall, 3),
        checkpoints_requested=after.requested - before.requested,
        checkpoint_write_ms=after.write_ms - before.write_ms,
        checkpoint_sync_ms=after.sync_ms - before.sync_ms,
        max_drop_checkpoint_wait_s=round(watch.max_checkpoint_wait_s, 3),
        max_drops_waiting_on_checkpoint=watch.max_waiting_drops,
        probe_samples=len(watch.probe_ms),
        probe_p50_ms=round(statistics.median(samples), 2),
        probe_p99_ms=round(samples[min(len(samples) - 1, len(samples) * 99 // 100)], 2),
        probe_max_ms=round(samples[-1], 2),
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=6, help="concurrent operations")
    n = parser.parse_args().n
    LOGS.mkdir(parents=True, exist_ok=True)
    probe_db = unique_db_name("dropbench_probe")
    dbs = [unique_db_name(f"dropbench_{i}") for i in range(n + 1)]
    for name in [probe_db, *dbs]:
        createdb(name)
    try:
        psql(
            probe_db,
            "CREATE TABLE probe (id bigserial primary key, v int);"
            "CREATE TABLE ballast (id bigserial primary key, v text);"
            "CREATE TABLE load (id bigserial primary key, v text);",
        )
        results: list[ScenarioResult] = []
        for db in dbs:
            populate(db)
        results.append(run_scenario("reset_alone", probe_db, dbs[:1], reset))
        results.append(run_scenario("reset_concurrent", probe_db, dbs[1:], reset))
        for db in dbs:
            populate(db)
        results.append(
            run_scenario(
                "drop_alone",
                probe_db,
                dbs[:1],
                drop,
            )
        )
        results.append(
            run_scenario(
                "drop_concurrent",
                probe_db,
                dbs[1:],
                drop,
            )
        )
    finally:
        for name in [*dbs, probe_db]:
            drop_now(name, force=True, timeout_seconds=PSQL_TIMEOUT_S)
    header = (
        f"{'scenario':<18}{'ops':>4}{'wall s':>9}{'ckpt req':>9}"
        f"{'max ckpt wait s':>16}{'drops waiting':>14}"
        f"{'probe p50':>10}{'p99':>9}{'max ms':>9}"
    )
    print(header)
    for r in results:
        print(
            f"{r.name:<18}{r.operations:>4}{r.wall_s:>9.2f}"
            f"{r.checkpoints_requested:>9}{r.max_drop_checkpoint_wait_s:>16.2f}"
            f"{r.max_drops_waiting_on_checkpoint:>14}{r.probe_p50_ms:>10.2f}"
            f"{r.probe_p99_ms:>9.2f}{r.probe_max_ms:>9.2f}"
        )
    out = LOGS / "bench_drop_database_checkpoint.json"
    out.write_text(json.dumps([asdict(r) for r in results], indent=2) + "\n")
    print(f"wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
