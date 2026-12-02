"""
A test that needs a second database asks the runner for it.

# hyper-test: unit

Run: uv run hyper-test runner_extra_databases

A handful of tests need two databases, because what they check only exists when
two databases differ: a route declared against a replica, a tenant pool, an
analytics store. The way to get the second one was to issue CREATE DATABASE
from inside the test. That statement is submitted while the runner's own
provisioning batch is still running — three hundred-odd creations, which
PostgreSQL largely serializes — so it joins the back of that queue, and the
matching DROP joins whatever queue exists by the time the file finishes. The
one file that did this was the slowest in the entire suite at 114 seconds, of
which its own assertions were about one.

The marker `hyper-test-databases` (written as a comment line, not spelled here,
so this file does not declare one) asks the runner for them by alias. They are
leased from the same slot pool as every other database the run hands out,
prepared in the same batch, waited on before the file starts, and reset and
released by the same teardown — never dropped. The test reads each back with
`isolated_database_url(alias=...)`.

These checks drive a real nested run whose scratch file declares two aliases
and then USES them — writing a distinguishing row into each of its three
databases and reading them all back — so the assertion is that the databases
exist, are distinct, and are the ones the aliases named. The rest cover what
the classifier must refuse, and what a test is told when it asks for an alias
nobody declared.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hyperdjango.test_runner import classify_test
from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    isolated_database_url,
    run_main,
    stub_scripts_dir,
)
from hyperdjango.testkit.dbslots import (
    SLOT_DB_NAME_RE,
    SlotPool,
    existing_slot_databases,
)

_PROJECT = Path(__file__).resolve().parent.parent
#: The nested run's discovery root: private scratch, never the repo's scripts/.
_STUBS = stub_scripts_dir("runner_extra_databases")

#: Marker lines assembled from parts so the classifier does not read THIS
#: file's prose or fixtures as its own declaration.
_HASH = "# hyper-"
_KIND_MARKER = f"{_HASH}test: db_isolated"
_DBS_MARKER = f"{_HASH}test-databases:"

_PATH_RE = re.compile(r"→ Run summary: (\S+)")

#: The scratch file the nested run executes: it asks for two extra databases,
#: writes a row naming each into all three, and reads them back. Anything less
#: would pass on a runner that handed over names of databases that do not
#: exist.
_USER_SOURCE = f'''"""A file that uses the databases it asked for.

{_KIND_MARKER}
"""

{_DBS_MARKER} replica, analytics

import asyncio
import json

from hyperdjango.database import Database
from hyperdjango.testkit import isolated_database_url


async def main() -> None:
    seen = {{}}
    for label, url in (
        ("primary", isolated_database_url()),
        ("replica", isolated_database_url(alias="replica")),
        ("analytics", isolated_database_url(alias="analytics")),
    ):
        db = Database(url)
        await db.connect()
        try:
            await db.execute("CREATE TABLE zz_probe (label text)")
            await db.execute("INSERT INTO zz_probe (label) VALUES ($1)", label)
            row = await db.query_val("SELECT label FROM zz_probe")
            name = await db.query_val("SELECT current_database()")
        finally:
            await db.disconnect()
        seen[label] = {{"read_back": row, "database": name}}
    print("ZZPROBE " + json.dumps(seen))
    print("3/3 passed, 0 failed")


asyncio.run(main())
'''


def _run_nested(pattern: str) -> tuple[str, Path | None]:
    res = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", pattern, "--scripts-only"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=300,
        # env-boundary: the nested run inherits this environment and discovers
        # the stub in its private root.
        env={**os.environ, SCRIPTS_DIR_ENV: str(_STUBS)},
    )
    out = res.stdout + res.stderr
    found = _PATH_RE.search(out)
    return out, Path(found.group(1)) if found else None


def _classify_source(*lines: str) -> object:
    _STUBS.mkdir(parents=True, exist_ok=True)
    path = _STUBS / "test_zz_extradb_classify.py"
    path.write_text("\n".join(lines) + "\n")
    try:
        return classify_test(path)
    finally:
        path.unlink(missing_ok=True)


def _check_classification() -> None:
    meta = _classify_source(_KIND_MARKER, f"{_DBS_MARKER} replica, Analytics ")
    check(
        "aliases are read, trimmed and lowercased",
        meta.extra_dbs == ("replica", "analytics"),
        f"got {meta.extra_dbs}",
    )
    check(
        "a file with no marker asks for none",
        _classify_source(_KIND_MARKER).extra_dbs == (),
    )
    check(
        "a marker described in prose is not a declaration",
        _classify_source(
            _KIND_MARKER,
            '"""Declare it with a ' + _DBS_MARKER + ' replica marker."""',
        ).extra_dbs
        == (),
    )

    for bad, why in (
        (f"{_DBS_MARKER} ", "an empty list"),
        (f"{_DBS_MARKER} 9lives", "an alias starting with a digit"),
        (f"{_DBS_MARKER} my-replica", "an alias with a dash"),
        (f"{_DBS_MARKER} replica, replica", "a repeated alias"),
    ):
        try:
            _classify_source(_KIND_MARKER, bad)
        except ValueError as exc:
            check(f"{why} is refused", "hyper-test-databases" in str(exc), str(exc))
        else:
            check(f"{why} is refused", False, "no error raised")

    try:
        _classify_source(f"{_HASH}test: unit", f"{_DBS_MARKER} replica")
    except ValueError as exc:
        check(
            "a kind with no database of its own is refused",
            "applies only to kinds" in str(exc),
            str(exc),
        )
    else:
        check("a kind with no database of its own is refused", False, "no error")


def _check_missing_alias_is_explained() -> None:
    """A test asking for an alias nobody declared is told exactly that."""
    try:
        isolated_database_url(alias="zz_never_declared")
    except RuntimeError as exc:
        message = str(exc)
        check(
            "the failure names the alias",
            "zz_never_declared" in message,
            message,
        )
        check(
            "and says how to declare it",
            "hyper-test-databases" in message,
            message,
        )
    else:
        check(
            "an undeclared alias is refused",
            False,
            "a URL was returned for a database nobody created",
        )


def _check_end_to_end() -> None:
    _STUBS.mkdir(parents=True, exist_ok=True)
    user = _STUBS / "test_zz_extradb_user.py"
    user.write_text(_USER_SOURCE)
    try:
        out, summary = _run_nested("zz_extradb_user")
        check("the nested run produced a summary", summary is not None, out[-800:])
        if summary is None:
            return
        payload = json.loads(summary.read_text())
        entry = next(
            (f for f in payload["files"] if f["name"] == "zz_extradb_user"), None
        )
        check("the scratch file is in the summary", entry is not None, out[-1500:])
        if entry is None:
            return
        check(
            "and it passed",
            entry["status"] == "pass",
            f"got {entry['status']}: see {payload['run']['transcript']}",
        )

        # Its stdout lives in the run transcript, at the offset the summary
        # published — so reading it back is also the first real use of that
        # index.
        transcript = Path(payload["run"]["transcript"]).read_bytes()
        record = transcript[
            entry["transcript_offset"] : entry["transcript_offset"]
            + entry["transcript_bytes"]
        ].decode("utf-8", "replace")
        probe = re.search(r"ZZPROBE (\{.*\})", record)
        check(
            "the scratch file reported what it saw", probe is not None, record[-1500:]
        )
        if probe is None:
            return

        seen = json.loads(probe.group(1))
        check(
            "all three databases answered",
            sorted(seen) == ["analytics", "primary", "replica"],
            f"got {sorted(seen)}",
        )
        for label in ("primary", "replica", "analytics"):
            check(
                f"the {label} database held the row written to it",
                seen[label]["read_back"] == label,
                f"got {seen[label]!r}",
            )
        names = {label: seen[label]["database"] for label in seen}
        check(
            "the three aliases named three different databases",
            len(set(names.values())) == 3,
            f"got {names}",
        )
        for label, name in names.items():
            check(
                f"the {label} database is a leased slot",
                SLOT_DB_NAME_RE.match(name) is not None,
                f"got {name!r}",
            )

        # The run releases what it leased, and drops none of it: a DROP
        # DATABASE forces a server-wide checkpoint that stalls every other
        # running file on the server, so an extra database is a slot like any
        # other — reset (its schemas dropped, no checkpoint) and released for
        # the next run.
        provisioning = payload["run"]["databases"]
        check(
            "the run leased its three databases from the pool",
            set(names.values()) <= set(provisioning["slots"])
            and provisioning["requested"] == 3
            and provisioning["created"] + provisioning["reused"] == 3,
            f"got {provisioning}",
        )
        check(
            "and none of them failed",
            provisioning["failed"] == 0,
            f"got {provisioning}",
        )
        check(
            "it reset every one as it released it, and dropped none",
            provisioning["reset_at_release"] == 3 and provisioning["dropped"] == 0,
            f"got {provisioning}",
        )
        present = existing_slot_databases(SlotPool.for_host().tag)
        check(
            "every one of them is still on the cluster, for the next run",
            set(names.values()) <= present,
            f"missing: {sorted(set(names.values()) - present)}",
        )
        check(
            "and how long provisioning took",
            provisioning["elapsed_s"] > 0,
            f"got {provisioning}",
        )
    finally:
        user.unlink(missing_ok=True)


def main() -> bool:
    try:
        _check_classification()
        _check_missing_alias_is_explained()
        _check_end_to_end()
    finally:
        shutil.rmtree(_STUBS.parent, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
