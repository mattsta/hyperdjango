"""Count the files a command makes PostgreSQL create under its data directory.

The test runner is the largest filesystem-event source on a developer machine,
and the reason is not the rows the tests write: every ``CREATE DATABASE`` copies
a template, and on PostgreSQL 18 a freshly created empty database is about three
hundred files. A run that provisions hundreds of databases therefore creates and
unlinks on the order of a hundred thousand files before a single test has
written a row — which is what drove ``fseventsd`` into tens of gigabytes of swap
and what the ``perf/fseventsd`` doctor check watches accumulate.

Measuring that is not a matter of counting what is left behind: the run drops
everything it made, so by the time it finishes the evidence is gone. This
samples instead. Every tick it walks ``base/`` — one readdir per database
directory, no stat calls — and unions what it sees into a set of
``(database oid, relation file)`` pairs. The union at the end is everything that
EXISTED at some point during the run; subtracting what was already there when
sampling started gives what the command created.

The measurement is a floor, not an upper bound: a file created and unlinked
inside one interval is never seen. Keep the interval well under the lifetime of
the thing being measured — a test database lives for seconds, the default half
second catches it — and the report states the interval so a reader can judge.

Usage:

    uv run python scripts/count_pg_file_churn.py --out logs/churn.json -- \\
        uv run hyper-test

Everything after ``--`` is the command to run and measure. The report is printed
and, with ``--out``, written as JSON so two runs can be compared directly.
"""

# hyper-test-scans: scratch

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

#: How often to walk the data directory, in seconds. Well under the lifetime of
#: a test database (seconds to minutes), which is what the measurement must not
#: miss.
DEFAULT_INTERVAL_S = 0.5

#: PostgreSQL's per-database subdirectory of the data directory.
BASE_DIRNAME = "base"


@dataclass(frozen=True, slots=True)
class ChurnReport:
    """What one measured command cost the PostgreSQL data directory."""

    data_dir: str
    command: str
    exit_code: int
    elapsed_s: float
    interval_s: float
    samples: int
    #: Relation files present in ``base/`` when sampling started.
    baseline_files: int
    #: Every relation file seen at any point, baseline included.
    distinct_files: int
    #: Database directories present when sampling started.
    baseline_databases: int
    #: Every database directory seen at any point, baseline included.
    distinct_databases: int

    @property
    def created_files(self) -> int:
        """Relation files this command brought into existence."""
        return self.distinct_files - self.baseline_files

    @property
    def created_databases(self) -> int:
        """Databases this command brought into existence."""
        return self.distinct_databases - self.baseline_databases

    def describe(self) -> str:
        per_db = (
            self.created_files / self.created_databases
            if self.created_databases
            else 0.0
        )
        return (
            f"PostgreSQL file churn under {self.data_dir}/{BASE_DIRNAME}\n"
            f"  command            {self.command}\n"
            f"  exit code          {self.exit_code}\n"
            f"  elapsed            {self.elapsed_s:.1f}s "
            f"({self.samples} samples at {self.interval_s}s)\n"
            f"  files created      {self.created_files}\n"
            f"  databases created  {self.created_databases}"
            f" ({per_db:.0f} files each)\n"
            f"  baseline           {self.baseline_files} files in "
            f"{self.baseline_databases} databases"
        )


def resolve_data_dir(explicit: str) -> Path:
    """The cluster's data directory: the argument, or what the server reports."""
    if explicit:
        return Path(explicit)
    proc = subprocess.run(
        ["psql", "-d", "postgres", "-tAc", "show data_directory"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            "could not ask PostgreSQL for its data directory "
            f"({proc.stderr.strip() or 'psql failed'}); pass --data-dir"
        )
    return Path(proc.stdout.strip())


@dataclass(slots=True)
class Sampler:
    """Walks ``base/`` on a tick and unions everything it ever sees."""

    base: Path
    interval_s: float
    seen_files: set[tuple[str, str]]
    seen_databases: set[str]
    samples: int = 0
    _stop: threading.Event = None  # type: ignore[assignment]

    @classmethod
    def create(cls, base: Path, interval_s: float) -> Sampler:
        return cls(
            base=base,
            interval_s=interval_s,
            seen_files=set(),
            seen_databases=set(),
            _stop=threading.Event(),
        )

    def sample(self) -> None:
        """One pass: readdir every database directory, union the names in.

        Directories appear and vanish underneath this walk by design, so a
        missing one is a database that was dropped between the two readdirs and
        is simply not counted twice.
        """
        try:
            db_dirs = list(os.scandir(self.base))
        except OSError:
            return
        for entry in db_dirs:
            if not entry.is_dir():
                continue
            self.seen_databases.add(entry.name)
            try:
                for rel in os.scandir(entry.path):
                    self.seen_files.add((entry.name, rel.name))
            except OSError:
                # The database was dropped mid-walk; what was already unioned
                # in stays counted, which is the truth about what existed.
                continue
        self.samples += 1

    def run_until_stopped(self) -> None:
        while not self._stop.is_set():
            self.sample()
            self._stop.wait(self.interval_s)
        # One final pass, so anything created just before the command exited is
        # counted rather than lost to the last interval.
        self.sample()

    def stop(self) -> None:
        self._stop.set()


def measure(command: list[str], data_dir: Path, interval_s: float) -> ChurnReport:
    """Run ``command`` to completion while sampling the data directory."""
    base = data_dir / BASE_DIRNAME
    if not base.is_dir():
        raise RuntimeError(f"{base} is not a directory — is --data-dir right?")

    sampler = Sampler.create(base, interval_s)
    sampler.sample()
    baseline_files = len(sampler.seen_files)
    baseline_databases = len(sampler.seen_databases)

    thread = threading.Thread(target=sampler.run_until_stopped, daemon=True)
    started = time.monotonic()
    thread.start()
    try:
        proc = subprocess.run(command, check=False)
    finally:
        sampler.stop()
        thread.join(timeout=interval_s * 10)
    elapsed = time.monotonic() - started

    return ChurnReport(
        data_dir=str(data_dir),
        command=" ".join(command),
        exit_code=proc.returncode,
        elapsed_s=elapsed,
        interval_s=interval_s,
        samples=sampler.samples,
        baseline_files=baseline_files,
        distinct_files=len(sampler.seen_files),
        baseline_databases=baseline_databases,
        distinct_databases=len(sampler.seen_databases),
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Count PostgreSQL data-directory file creations during a command.",
    )
    parser.add_argument("--data-dir", default="", help="Cluster data directory")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL_S)
    parser.add_argument("--out", default="", help="Write the report as JSON here")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)

    command = [a for a in args.command if a != "--"]
    if not command:
        parser.error("give a command after --, e.g. -- uv run hyper-test")

    report = measure(command, resolve_data_dir(args.data_dir), interval_s=args.interval)
    print(report.describe())
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        payload = asdict(report)
        payload["created_files"] = report.created_files
        payload["created_databases"] = report.created_databases
        out.write_text(json.dumps(payload, indent=2) + "\n")
        print(f"→ {out}")
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
