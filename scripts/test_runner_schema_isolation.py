"""A test file that owns its tables is given a schema, not a database.

# hyper-test: unit

Run: uv run hyper-test runner_schema_isolation

Every db_isolated file and every isolated e2e group used to be given a database
of its own, created empty and dropped when the run ended. That is correct and
enormously expensive: PostgreSQL implements CREATE DATABASE by copying the
template catalogue, about three hundred files on version 18, so a full run
created and unlinked 135,347 files across 341 databases before a single test
wrote a row — three quarters of everything the run touched under the data
directory, and the reason this runner was the largest filesystem-event source on
a developer's machine.

Isolation of NAMES does not need a database. The run now leases one (a slot
from the host's pool), creates a schema per file inside it, and hands each file a
locator carrying that schema, which the native driver applies as a connection
startup parameter so it holds for every connection of the pool. A file that
needs a whole database — because it depends on something PostgreSQL scopes to a
database rather than to a namespace, such as LISTEN/NOTIFY, a catalogue query
about a name other files also create, or CREATE DATABASE itself — declares
`hyper-test-isolation: database` (written as a comment line, not spelled here,
so this file does not declare one).

The end-to-end check drives a real nested run of two scratch files that create
the SAME table name and write a different row into it, then read it back and
report what they saw. It asserts three things together, because no one of them
is enough: both files pass, each reads back only its own row, and the nested
run's own summary says it leased ONE database and made TWO schemas. A runner that
still minted a database per file would pass the first two and fail the third; a
runner that handed out schemas without the search path reaching the driver would
fail the first two on a table that already exists.

The rest cover what the classifier must read and refuse, the shape of the
locator a target hands out — libpq's `options` spelling, so the one string works
for psql and Django as well as this driver — and that the run database's name is
a slot's, outside the pattern `--prune-dbs` reclaims: a slot is reset and
reused, and a killed run's lease is released by the kernel.

Peak RSS from the run JSON: 159.1 MB — a nested runner plus two trivial files.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hyperdjango.test_runner import DbTarget, classify_test
from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    stub_scripts_dir,
)
from hyperdjango.testkit.dbslots import SLOT_DB_NAME_RE, slot_db_name
from hyperdjango.testkit.naming import (
    TEST_DB_NAME_RE,
    e2e_schema_name,
    runner_schema_name,
)

_PROJECT = Path(__file__).resolve().parent.parent
#: The nested run's discovery root: private scratch, never the repo's scripts/.
_STUBS = stub_scripts_dir("runner_schema_isolation")

#: Marker lines assembled from parts so the classifier does not read THIS
#: file's prose as its own declaration.
_HASH = "# hyper-"
_KIND_MARKER = f"{_HASH}test: db_isolated"
_ISO_MARKER = f"{_HASH}test-isolation:"

_PATH_RE = re.compile(r"→ Run summary: (\S+)")

#: Both scratch files create this table. Under schema isolation that is two
#: tables; under no isolation at all the second CREATE collides.
_SHARED_TABLE = "zz_schemaiso_rows"

_USER_SOURCE = '''"""A file that creates a table every other file also creates.

{kind}
"""

import asyncio
import json

from hyperdjango.database import Database
from hyperdjango.testkit import isolated_database_url

TAG = "{tag}"


async def main() -> None:
    db = Database(isolated_database_url())
    await db.connect()
    try:
        await db.execute(
            "CREATE TABLE {table} (tag text primary key)"
        )
        await db.execute("INSERT INTO {table} (tag) VALUES ($1)", TAG)
        rows = await db.query("SELECT tag FROM {table} ORDER BY tag")
        schema = await db.query_val("SELECT current_schema()")
        database = await db.query_val("SELECT current_database()")
    finally:
        await db.disconnect()
    print(
        "ZZISO "
        + json.dumps(
            {{
                "tag": TAG,
                "rows": [r["tag"] for r in rows],
                "schema": schema,
                "database": database,
            }}
        )
    )
    print("1/1 passed, 0 failed")


asyncio.run(main())
'''


def _run_nested(pattern: str) -> tuple[str, Path | None]:
    res = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", pattern, "--scripts-only"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        # env-boundary: the nested run inherits this environment and discovers
        # the stubs in their private root.
        env={**os.environ, SCRIPTS_DIR_ENV: str(_STUBS)},
    )
    out = res.stdout + res.stderr
    found = _PATH_RE.search(out)
    return out, Path(found.group(1)) if found else None


def _classify_source(*lines: str) -> object:
    _STUBS.mkdir(parents=True, exist_ok=True)
    path = _STUBS / "test_zz_schemaiso_classify.py"
    path.write_text("\n".join(lines) + "\n")
    try:
        return classify_test(path)
    finally:
        path.unlink(missing_ok=True)


def _check_classification() -> None:
    check(
        "a file with no marker takes the default",
        _classify_source(_KIND_MARKER).isolation == "",
    )
    check(
        "a declared database isolation is read",
        _classify_source(_KIND_MARKER, f"{_ISO_MARKER} database").isolation
        == "database",
    )
    check(
        "a marker described in prose is not a declaration",
        _classify_source(
            _KIND_MARKER,
            '"""Declare it with an ' + _ISO_MARKER + ' database marker."""',
        ).isolation
        == "",
    )
    try:
        _classify_source(_KIND_MARKER, f"{_ISO_MARKER} tablespace")
    except ValueError as exc:
        check("an unknown level is refused", "hyper-test-isolation" in str(exc))
    else:
        check("an unknown level is refused", False, "no error raised")

    try:
        _classify_source(f"{_HASH}test: unit", f"{_ISO_MARKER} database")
    except ValueError as exc:
        check(
            "a kind with no tables of its own is refused",
            "applies only to kinds" in str(exc),
            str(exc),
        )
    else:
        check("a kind with no tables of its own is refused", False, "no error")


def _check_target_shapes() -> None:
    """What a file is handed, and what makes two targets different."""
    whole = DbTarget(database="hd_t7_99")
    part = DbTarget(database="hd_run_99", schema="t7")

    check(
        "a database target's locator carries only the test session options",
        whole.url.endswith("/hd_t7_99?options=-csynchronous_commit%3Doff"),
        whole.url,
    )
    check(
        "a schema target's locator adds its schema to libpq's options parameter",
        part.url.endswith(
            "/hd_run_99?options=-csynchronous_commit%3Doff%20-csearch_path%3Dt7%2Cpublic"
        ),
        part.url,
    )
    check(
        "the file's own schema comes before public, so it is created in",
        part.search_path == "t7,public",
        part.search_path,
    )
    check(
        "a libpq client with no locator gets the same schema",
        part.pg_options == "-csynchronous_commit=off -csearch_path=t7,public"
        and whole.pg_options == "-csynchronous_commit=off",
        f"{part.pg_options!r} {whole.pg_options!r}",
    )
    check(
        "two schemas in one database are two identities",
        DbTarget(database="hd_run_99", schema="t8").key != part.key,
        part.key,
    )


def _check_names() -> None:
    """A run database is reclaimable, and a schema name always fits."""
    name = slot_db_name("0a1b2c", 3)
    check(
        "the run database is a leased slot, which --prune-dbs never reclaims",
        SLOT_DB_NAME_RE.match(name) is not None and TEST_DB_NAME_RE.match(name) is None,
        name,
    )
    check(
        "a per-file schema is named from the same counter",
        runner_schema_name(7) == "t7",
    )
    long_tag = "test_e2e_" + "x" * 120
    schema = e2e_schema_name(long_tag)
    check(
        "a long group tag is trimmed to a legal identifier, keeping its tail",
        len(schema) == 63 and schema.startswith("e2e_") and schema.endswith("x"),
        f"{len(schema)} {schema}",
    )


def _check_end_to_end() -> None:
    _STUBS.mkdir(parents=True, exist_ok=True)
    files = {
        _STUBS / "test_zz_schemaiso_a.py": "alpha",
        _STUBS / "test_zz_schemaiso_b.py": "beta",
    }
    for path, tag in files.items():
        path.write_text(
            _USER_SOURCE.format(kind=_KIND_MARKER, tag=tag, table=_SHARED_TABLE)
        )
    try:
        out, summary = _run_nested("zz_schemaiso")
    finally:
        for path in files:
            path.unlink(missing_ok=True)

    if not check("the nested run wrote a summary", summary is not None, out[-400:]):
        return
    # A PASSING file's output is in the run TRANSCRIPT, not on the runner's own
    # stdout: the runner writes one transcript per run and a per-file log only
    # for a file somebody will need to read.
    transcript = summary.with_suffix("").with_suffix(".subprocess.log")
    if not check("and a transcript beside it", transcript.is_file(), str(transcript)):
        return
    reported = transcript.read_text(errors="replace")
    seen = [
        json.loads(line.split(" ", 1)[1])
        for line in reported.splitlines()
        if line.startswith("ZZISO ")
    ]
    if not check(
        "both files ran and reported",
        len(seen) == 2,
        f"{len(seen)} report(s); tail: {reported[-600:]}",
    ):
        return

    by_tag = {entry["tag"]: entry for entry in seen}
    check(
        "each file read back only its own row from the shared table name",
        by_tag["alpha"]["rows"] == ["alpha"] and by_tag["beta"]["rows"] == ["beta"],
        str(by_tag),
    )
    check(
        "both were in the same database",
        by_tag["alpha"]["database"] == by_tag["beta"]["database"],
        f"{by_tag['alpha']['database']} vs {by_tag['beta']['database']}",
    )
    check(
        "and in different schemas, neither of them public",
        by_tag["alpha"]["schema"] != by_tag["beta"]["schema"]
        and "public" not in (by_tag["alpha"]["schema"], by_tag["beta"]["schema"]),
        f"{by_tag['alpha']['schema']} vs {by_tag['beta']['schema']}",
    )

    payload = json.loads(summary.read_text())
    provisioned = payload["run"]["databases"]
    check(
        "the nested run leased ONE database for two files",
        provisioned["requested"] == 1
        and provisioned["created"] + provisioned["reused"] == 1
        and len(provisioned["slots"]) == 1,
        str(provisioned),
    )
    check(
        "and a schema for each of them",
        provisioned["schemas_created"] == 2,
        str(provisioned),
    )


def main() -> bool:
    try:
        _check_classification()
        _check_target_shapes()
        _check_names()
        _check_end_to_end()
    finally:
        shutil.rmtree(_STUBS.parent, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
