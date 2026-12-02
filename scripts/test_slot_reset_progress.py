"""A slot that is not ready is never used; a big reset runs by progress.

Run: uv run hyper-test slot_reset_progress

What was wrong, in the closing ReleaseSafe run: the run database slot of the
previous full run held ~566 schemas. Its reset — one psql script dropping 32
schemas per statement, bounded by a TOTAL 180 s — was still dropping when it
was killed at release, and again when the next run leased it. The runner
printed "1 test database slot(s) could not be made ready", WARNED, and went
ahead: "Leased 43/44 database(s) … and 0/566 schema(s)", ``public`` had been
dropped and not recreated, and 446 files failed with 1,381 × "no schema has
been selected to create in". Measured here, loaded: 32 ORM-shaped schemas
(8,095 relations) take 24 s as one ``DROP SCHEMA`` and 10 s as eight of ~1,000
relations — the cost grows faster than the relations dropped, so the big
statements of a big reset were the slowest part, and nothing bounded them
except the total.

The fix (``testkit.dbslots``, ``test_runner``): a lease PROBES a slot instead
of resetting it — a dirty slot is set aside, replaced by another, and reset
when the run releases it; a slot that cannot be made ready refuses the run by
name before any file starts. The reset plans its schema batches in SQL (at
most 1,000 relations or 32 schemas each, each its own transaction), prints a
progress line after each, and is stopped only when it stops printing.

What this file proves, on a private pool (``HYPER_TEST_SLOTS_DIR`` in this
process's scratch):

* a slot that cannot be made ready (its database refuses connections) makes
  the runner exit non-zero with the slot's name and "No file ran", and no
  file — not even one that needs no database — ran;
* a slot left dirty by a previous tenant is set aside: the run passes on
  another slot, reports one slot set aside, and the dirty one is empty once
  the run has released it;
* a slot holding 70 schemas (1,680 relations) resets in several batches, each
  reported as it finishes, numbered 1..n of n, none over the relation bound by
  more than one schema, and comes back empty;
* a psql session that keeps writing is never stopped, however long it runs,
  and one that goes silent is stopped after the bound, with the last line it
  wrote, and its statement is ended on the server.

Peak RSS from the run JSON: 107 MB (the file and two nested runners over two stubs).
"""

# hyper-test-scans: scratch

# hyper-test: unit
# hyper-test-timeout: 600
# hyper-test-concurrency: low

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    scratch_dir,
    stub_scripts_dir,
    wait_until,
)
from hyperdjango.testkit.dbslots import (
    RESET_BATCH_RELATIONS,
    SLOTS_DIR_ENV,
    SlotPool,
    SlotState,
    _application_name,
    _psql_watched,
    existing_slot_databases,
    prepare_slot,
    reset_slot,
    residue,
)

_PROJECT = Path(__file__).resolve().parent.parent
_WORK = scratch_dir("slot_reset_progress")
_ROOT = _WORK / "slots"
_STUBS = stub_scripts_dir("slot_reset_progress")
_MARKS = _WORK / "ran"

_PSQL_TIMEOUT_S = 120
_NESTED_TIMEOUT_S = 400

_HASH = "# hyper-"
_PATH_RE = re.compile(r"→ Run summary: (\S+)")

#: Schemas and tables of the large reset: 70 schemas of 8 tables with a
#: serial key (table, key index, sequence) — 24 relations a schema.
_BIG_SCHEMAS = 70
_BIG_TABLES = 8

#: A stub that records that it ran, then uses its database.
_DB_STUB = '''"""Records that it ran and creates a table in its database.

{kind}
"""

import asyncio
from pathlib import Path

from hyperdjango.database import Database
from hyperdjango.testkit import isolated_database_url

Path({mark!r}).write_text("ran")


async def main() -> None:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        await db.execute("CREATE TABLE zz_progress_rows (v int)")
        n = await db.query_val("SELECT count(*) FROM zz_progress_rows")
    finally:
        await db.disconnect()
    print("1/1 passed, 0 failed" if n == 0 else "0/1 passed, 1 failed")


asyncio.run(main())
'''

#: A stub that needs no database and records that it ran.
_UNIT_STUB = '''"""Records that it ran.

{kind}
"""

from pathlib import Path

Path({mark!r}).write_text("ran")
print("1/1 passed, 0 failed")
'''


def _psql(database: str, sql: str) -> str:
    done = subprocess.run(
        ["psql", "-X", "-At", "-v", "ON_ERROR_STOP=1", "-d", database],
        input=sql,
        capture_output=True,
        text=True,
        timeout=_PSQL_TIMEOUT_S,
        check=False,
    )
    return done.stdout.strip() if done.returncode == 0 else f"ERROR {done.stderr}"


def _ready_slot(pool: SlotPool, index: int) -> str:
    """Slot ``index`` of the private pool, existing and empty, not leased."""
    lease = pool.try_lease(index)
    assert lease is not None, f"slot {index} of the private pool is held"
    try:
        exists = lease.name in existing_slot_databases(pool.tag)
        report = prepare_slot(pool, lease.name, exists)
        if report.state is SlotState.DIRTY:
            report = reset_slot(lease.name)
        assert report.state in (SlotState.CREATED, SlotState.REUSED), str(report)
    finally:
        lease.release()
    return lease.name


@dataclass(frozen=True, slots=True)
class NestedRun:
    returncode: int
    output: str
    databases: dict[str, int | float | list[str]]


def _nested_run(pattern: str) -> NestedRun:
    done = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", pattern, "--scripts-only"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=_NESTED_TIMEOUT_S,
        check=False,
        # env-boundary: the nested run discovers the stubs in their private
        # root and leases from the private pool.
        env={**os.environ, SCRIPTS_DIR_ENV: str(_STUBS), SLOTS_DIR_ENV: str(_ROOT)},
    )
    out = done.stdout + done.stderr
    found = _PATH_RE.search(out)
    databases: dict[str, int | float | list[str]] = {}
    if found is not None and Path(found.group(1)).is_file():
        summary = json.loads(Path(found.group(1)).read_text())
        databases = summary["run"]["databases"]
    return NestedRun(done.returncode, out, databases)


def _write_stubs() -> None:
    _STUBS.mkdir(parents=True, exist_ok=True)
    _MARKS.mkdir(parents=True, exist_ok=True)
    (_STUBS / "test_zz_progress_db.py").write_text(
        _DB_STUB.format(
            kind=f"{_HASH}test: db_isolated\n{_HASH}test-isolation: database",
            mark=str(_MARKS / "db"),
        )
    )
    (_STUBS / "test_zz_progress_unit.py").write_text(
        _UNIT_STUB.format(kind=f"{_HASH}test: unit", mark=str(_MARKS / "unit"))
    )


def _clear_marks() -> None:
    for mark in _MARKS.glob("*"):
        mark.unlink()


# ── A slot that cannot be made ready refuses the run ─────────────────────


def _check_unready_slot_refuses_the_run() -> None:
    pool = SlotPool(_ROOT)
    name = _ready_slot(pool, 0)
    _clear_marks()
    out = _psql("postgres", f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS false')
    check("the slot is made to refuse connections", "ERROR" not in out, out)
    try:
        run = _nested_run("zz_progress")
    finally:
        _psql("postgres", f'ALTER DATABASE "{name}" ALLOW_CONNECTIONS true')
    check(
        "the run exits non-zero",
        run.returncode not in (0, None),
        f"exit {run.returncode}",
    )
    check(
        "it refuses by name, saying no file ran",
        "Refusing the run" in run.output
        and name in run.output
        and "No file ran" in run.output,
        run.output[-1500:],
    )
    check(
        "no file ran — not even one that needs no database",
        not (_MARKS / "db").exists() and not (_MARKS / "unit").exists(),
        str(sorted(p.name for p in _MARKS.glob("*"))),
    )
    check(
        "nothing failed against the unready database",
        "no schema has been selected" not in run.output,
    )


# ── A dirty slot is set aside, replaced, and reset at release ────────────


def _check_dirty_slot_is_set_aside() -> None:
    pool = SlotPool(_ROOT)
    name = _ready_slot(pool, 0)
    _ready_slot(pool, 1)
    out = _psql(
        name,
        "CREATE SCHEMA left_by_a_dead_run; CREATE TABLE left_by_a_dead_run.t (v int);",
    )
    check("a previous tenant left objects in slot 0", "ERROR" not in out, out)
    check("residue counts them", residue(name) > 0)
    _clear_marks()
    run = _nested_run("zz_progress_db")
    check(
        "the run passes on another slot",
        run.returncode == 0 and (_MARKS / "db").exists(),
        run.output[-1500:],
    )
    slots = run.databases.get("slots", [])
    check(
        "it reports the dirty slot set aside and a replacement leased",
        run.databases.get("set_aside") == 1
        and run.databases.get("failed") == 0
        and isinstance(slots, list)
        and name in slots
        and len(slots) == 2,
        str(run.databases),
    )
    check(
        "the dirty slot is empty once the run has released it",
        residue(name) == 0,
        str(residue(name)),
    )


# ── A large slot resets in bounded batches, with progress ────────────────


def _check_large_slot_resets_in_batches() -> None:
    pool = SlotPool(_ROOT)
    lease = pool.lease(1, start=2)[0]
    try:
        exists = lease.name in existing_slot_databases(pool.tag)
        made = prepare_slot(pool, lease.name, exists)
        check(
            "the large slot is ready to be filled",
            made.state is not SlotState.FAILED,
            str(made),
        )
        # Built one schema per statement batch, so no single input is large.
        for s in range(_BIG_SCHEMAS):
            ddl = f"CREATE SCHEMA big_{s};" + "".join(
                f"CREATE TABLE big_{s}.t{t} (id serial PRIMARY KEY);"
                for t in range(_BIG_TABLES)
            )
            out = _psql(lease.name, ddl)
            if "ERROR" in out:
                check("the large slot is filled", False, out)
                return
        relations = int(
            _psql(
                lease.name,
                "SELECT count(*) FROM pg_class c JOIN pg_namespace n "
                "ON n.oid = c.relnamespace WHERE n.nspname LIKE 'big\\_%'",
            )
        )
        check(
            "the large slot holds its relations",
            relations >= _BIG_SCHEMAS * _BIG_TABLES * 3,
            str(relations),
        )
        seen: list[str] = []
        report = reset_slot(lease.name, lambda _name, batch: seen.append(batch))
        check(
            "the reset succeeds and the slot is empty",
            report.state is SlotState.REUSED and residue(lease.name) == 0,
            str(report),
        )
        parsed = [re.fullmatch(r"(\d+)/(\d+) (\d+)", b) for b in seen]
        check(
            "every batch was reported as it finished",
            all(m is not None for m in parsed) and len(seen) == report.batches,
            f"{seen} ({report.batches} batches)",
        )
        numbers = [(int(m[1]), int(m[2]), int(m[3])) for m in parsed if m]
        total = numbers[0][1] if numbers else 0
        check(
            "the schemas went in several batches, numbered 1..n of n",
            total >= 3
            and [k for k, _, _ in numbers] == list(range(1, total + 1))
            and all(n == total for _, n, _ in numbers),
            str(numbers),
        )
        per_schema = _BIG_TABLES * 3
        check(
            "no batch passed the relation bound by more than one schema",
            all(r <= RESET_BATCH_RELATIONS + per_schema for _, _, r in numbers),
            str(numbers),
        )
    finally:
        lease.release()


# ── A step is stopped for silence, never for its length ──────────────────


def _check_steps_are_bounded_by_silence() -> None:
    pool = SlotPool(_ROOT)
    name = _ready_slot(pool, 0)
    # Twelve steps, 0.5 s apart: 6 s in all against a 3 s bound.
    moving = "".join(f"SELECT 'step {n}' FROM pg_sleep(0.5);\n" for n in range(12))
    run = _psql_watched(name, moving, stall_s=3.0)
    check(
        "a session that keeps writing is never stopped",
        not run.stalled and run.returncode == 0 and run.last == "step 11",
        repr(run),
    )
    run = _psql_watched(
        name, "SELECT 'before the silence';\nSELECT pg_sleep(600);\n", stall_s=3.0
    )
    check(
        "a session that goes silent is stopped, with its last line",
        run.stalled and run.last == "before the silence",
        repr(run),
    )
    application = _application_name(name).replace("'", "''")

    def _backends_left() -> str:
        return _psql(
            "postgres",
            "SELECT count(*) FROM pg_stat_activity "
            f"WHERE application_name = '{application}'",
        )

    ended = True
    try:
        # Termination is asynchronous: the backend is gone once it has
        # noticed; the wait is for that condition.
        wait_until(lambda: _backends_left() == "0", timeout_s=60, desc="backend ended")
    except TimeoutError:
        ended = False
    check("and its statement was ended on the server", ended, _backends_left())


def main() -> bool:
    shutil.rmtree(_WORK, ignore_errors=True)
    _ROOT.mkdir(parents=True, exist_ok=True)
    try:
        _write_stubs()
        _check_unready_slot_refuses_the_run()
        _check_dirty_slot_is_set_aside()
        _check_large_slot_resets_in_batches()
        _check_steps_are_bounded_by_silence()
    finally:
        # The pool's databases stay on the server as orphans of a vanished
        # pool; the outermost run reclaims them when it ends alone on the host.
        shutil.rmtree(_WORK, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
