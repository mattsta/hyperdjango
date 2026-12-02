"""
hyper-test CLI flag validation.

# hyper-test: unit

Run: uv run hyper-test runner_cli

``hyper-test --help`` must print usage and exit 0, and an unknown ``--flag``
must print usage and exit 2 — in both cases WITHOUT launching the suite,
opening a session log, or touching a database. Flags are validated up front so
a typo can never cost a multi-minute full run.

That same up-front validation is checked against the usage text a reader is
sent to. Every long option the docstring advertises must be in the accepted
set, because a flag that is documented and unaccepted is worse than one that is
neither: the reader follows the documentation, the validator answers "unknown
option", and the working implementation behind it is never reached. That is
what happened to ``--prune-dbs``, the documented way to reclaim a cluster full
of databases abandoned by killed runs, so it is also exercised end to end here.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

from hyperdjango import test_runner
from hyperdjango.test_runner import (
    _HELP_FLAGS,
    _KNOWN_FLAGS,
    _usage,
    classify_test,
    discover_tests,
    scripts_root,
)
from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    scratch_dir,
    stub_scripts_dir,
)
from hyperdjango.testkit.dbslots import SlotState
from hyperdjango.testkit.naming import e2e_schema_name

_PROJECT = Path(__file__).resolve().parent.parent
_LOG_DIR = _PROJECT / "logs" / "test_runs"

#: Long options as they appear in the usage text's own example lines.
_USAGE_FLAG_RE = re.compile(r"--[a-z][a-z0-9-]*")


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", *args],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=60,
    )


def _logs_for_slugs(*slugs: str) -> set[str]:
    """Session logs whose filename carries one of these run slugs.

    Keyed on the slug rather than on "any new file in the directory": this file
    runs inside the parallel fleet alongside other tests that invoke the runner
    (and alongside the enclosing run itself), so a whole-directory snapshot
    fails whenever somebody else's run happens to land between the two reads.
    A rejected flag is proved to have opened nothing by the absence of a log
    named after it, which is true no matter who else is writing.
    """
    if not _LOG_DIR.exists():
        return set()
    marks = tuple(f"_{slug}." for slug in slugs)
    return {p.name for p in _LOG_DIR.iterdir() if any(m in p.name for m in marks)}


def main() -> bool:
    #: The slugs the runner would derive for the flags rejected below, and
    #: therefore the filenames it would open if validation let them through.
    rejected_slugs = ("help", "h", "bogus_flag")
    before = _logs_for_slugs(*rejected_slugs)

    for flag in ("--help", "-h"):
        res = _run(flag)
        check(f"{flag} exits 0", res.returncode == 0, f"rc={res.returncode}")
        check(f"{flag} prints usage", "Usage:" in res.stdout, res.stdout[:200])
        check(
            f"{flag} does not start a run",
            "Session log:" not in res.stdout and "Test Runner" not in res.stdout,
        )

    res = _run("--bogus-flag")
    check("unknown flag exits 2", res.returncode == 2, f"rc={res.returncode}")
    check("unknown flag is named", "--bogus-flag" in res.stderr, res.stderr[:200])
    check("unknown flag prints usage", "Usage:" in res.stderr)
    check("unknown flag does not start a run", "Session log:" not in res.stdout)

    after = _logs_for_slugs(*rejected_slugs)
    check(
        "no session log written for a flag that never started a run",
        after == before,
        f"appeared: {sorted(after - before)}",
    )

    _check_git_decides_discovery()
    _check_discovery_root()
    _check_documented_flags_are_accepted()
    _check_prune_dbs_reaches_its_handler()
    _check_e2e_database_model()
    _check_database_provisioning_settles()
    _check_timeout_is_not_reported_as_a_signal()
    _check_orphan_reaper()
    _check_app_runner_forwards_database()
    return finish()


#: Built from parts so the marker gate does not count it as this file's marker.
_UNIT_MARKER = "# hyper-" + "test: unit"


def _check_git_decides_discovery() -> None:
    """In a root git governs, git says which files are tests.

    An untracked test named explicitly by pattern is runnable without staging;
    unnamed untracked files stay skipped as local scratch. A file git IGNORES
    is not a test at all: the repository's `scripts/*_debug.py` says so.
    `hyper-test template` once selected a gitignored debug file by substring,
    it had no marker, and the marker gate aborted the whole run on a file
    nobody asked for.

    The root is a work tree of its own in this process's scratch, with its own
    ignore rule and one staged test, so nothing is written into the
    repository's ``scripts/`` where the tree-scanning gates would read it.
    """
    root = stub_scripts_dir("runner_cli_git_root")
    shutil.rmtree(root.parent, ignore_errors=True)
    root.mkdir(parents=True)
    try:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True, timeout=30)
        (root / ".gitignore").write_text("*_debug.py\n")
        tracked = root / "test_zz_runner_cli_tracked.py"
        tracked.write_text(f"{_UNIT_MARKER}\n")
        subprocess.run(["git", "add", tracked.name], cwd=root, check=True, timeout=30)
        scratch = root / "test_zz_runner_cli_scratch.py"
        scratch.write_text(f"{_UNIT_MARKER}\n")
        ignored = root / "test_zz_runner_cli_debug.py"
        ignored.write_text("x = 1\n")  # no marker, like a real debug file

        unnamed = discover_tests(root)
        named = discover_tests(root, ["zz_runner_cli_scratch"])
        by_pattern = discover_tests(root, ["zz_runner_cli"])
        by_name = discover_tests(root, ["zz_runner_cli_debug"])
        check("a tracked file is discovered unnamed", tracked in unnamed)
        check("untracked file skipped when unnamed", scratch not in unnamed)
        check("untracked file included when named", scratch in named)
        check("tracked files still discovered when naming", tracked in named)
        check(
            "a gitignored debug file is not discovered by a pattern",
            ignored not in by_pattern,
        )
        check(
            "a gitignored debug file is not discovered even by its name",
            ignored not in by_name,
        )
        check("the untracked scratch file beside it still is", scratch in by_pattern)

        # Discovery asks git which files it ignores ONCE per root, however
        # many tests there are: asked per file it forked the runner ~1,400
        # times on every start.
        for index in range(30):
            extra = root / f"test_zz_runner_cli_many_{index}.py"
            extra.write_text(f"{_UNIT_MARKER}\n")
        subprocess.run(["git", "add", "."], cwd=root, check=True, timeout=30)
        with mock.patch.object(
            test_runner,
            "_git_ignored_test_names",
            wraps=test_runner._git_ignored_test_names,
        ) as asked:
            many = discover_tests(root)
        check("all the tracked files are discovered", len(many) >= 31, f"{len(many)}")
        check(
            "git is asked for the ignored files once per discovery",
            asked.call_count == 1,
            f"{asked.call_count} calls for {len(many)} files",
        )
    finally:
        shutil.rmtree(root.parent, ignore_errors=True)


def _check_discovery_root() -> None:
    """The runner discovers where it is told to, and only there.

    Unset, the root is the repository's ``scripts/``. Named, it is that
    directory: a root git ignores (this process's scratch) is trusted whole, so
    every ``test_*.py`` in it is a test, tracked or not — and a run pointed at
    it lists the stub and none of the repository's own tests.
    """
    check(
        "the default discovery root is the repository's scripts/",
        scripts_root(_PROJECT) == _PROJECT / "scripts",
        str(scripts_root(_PROJECT)),
    )
    root = stub_scripts_dir("runner_cli_root")
    shutil.rmtree(root.parent, ignore_errors=True)
    root.mkdir(parents=True)
    try:
        stub = root / "test_zz_runner_cli_rooted.py"
        stub.write_text(f"{_UNIT_MARKER}\n")
        check(
            "an ignored root is trusted whole",
            discover_tests(root) == [stub],
            str(discover_tests(root)),
        )
        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "hyperdjango.test_runner",
                # A pattern keeps this a targeted run (a shared host lock),
                # and it matches this very file in the repository's scripts/.
                "runner_cli",
                "--list",
                "--scripts-only",
                "--no-log",
            ],
            cwd=_PROJECT,
            capture_output=True,
            text=True,
            timeout=60,
            # env-boundary: the nested runner inherits this environment with
            # its discovery root pointed at the private stub directory.
            env={**os.environ, SCRIPTS_DIR_ENV: str(root)},
        )
        check(
            "a run pointed at the root lists its stub",
            "zz_runner_cli_rooted" in res.stdout,
            res.stdout[-600:] + res.stderr[-600:],
        )
        check(
            "and none of the repository's own tests",
            "runner_cli" not in res.stdout.replace("zz_runner_cli_rooted", ""),
            res.stdout[-600:],
        )
    finally:
        shutil.rmtree(root.parent, ignore_errors=True)


def _check_documented_flags_are_accepted() -> None:
    """Every long option the usage text advertises survives validation.

    The validator rejects anything starting with ``-`` that is not in the
    accepted set, and it runs before any handler. A flag present in the
    documentation and absent from that set is therefore dead on arrival, and
    nothing says so — the reader gets "unknown option" for a feature the same
    text told them to use.
    """
    documented = {
        flag
        for line in _usage().splitlines()
        if "hyper-test" in line
        for flag in _USAGE_FLAG_RE.findall(line)
    }
    check(
        "the usage text advertises flags at all",
        len(documented) >= 5,
        f"found {sorted(documented)}",
    )
    missing = sorted(documented - _KNOWN_FLAGS - _HELP_FLAGS)
    check(
        "every documented flag is accepted by the validator",
        not missing,
        f"documented but rejected as unknown: {', '.join(missing)}",
    )


def _check_prune_dbs_reaches_its_handler() -> None:
    """``--prune-dbs`` runs the pruner and reports, instead of exiting 2.

    Asserted on the outcome a caller gets: the exit status is the pruner's own
    (0, or 1 when a drop timed out) and never the validator's 2, and the report
    line the pruner prints is on stdout. A reclaimer that is unreachable leaves
    every killed run's databases on the cluster, and each one makes the next
    run's CREATE DATABASE slower.
    """
    res = _run("--prune-dbs")
    check(
        "--prune-dbs is not rejected as an unknown option",
        res.returncode != 2 and "unknown option" not in res.stderr,
        f"rc={res.returncode} stderr={res.stderr[:300]}",
    )
    check(
        "--prune-dbs prints the pruner's report",
        "Pruned orphan test databases" in res.stdout,
        f"rc={res.returncode} stdout={res.stdout[-300:]!r}",
    )
    check(
        "--prune-dbs exits with the pruner's own status",
        res.returncode in (0, 1),
        f"rc={res.returncode}",
    )


def _check_database_provisioning_settles() -> None:
    """A slot that cannot be made ready refuses the run, by name.

    Slots are made ready before any file starts. A createdb that errors (or
    cannot be started at all) must come back FAILED — never as a database
    that is ready — and the refusal the runner raises must name each one with
    what the server said, so the run stops there instead of every file
    failing against a database that is not ready.
    """
    from hyperdjango import test_runner

    calls: list[str] = []
    fail = "hd_slot_0a1b2c_900"
    boom = "hd_slot_0a1b2c_901"

    def _fake_run(cmd, **_kwargs):
        # createdb <flags> <name> <description>: the name is second to last.
        name = cmd[-2]
        calls.append(name)
        if name == boom:
            raise OSError("createdb unavailable")
        return subprocess.CompletedProcess(cmd, 1, "", "permission denied")

    real_run = test_runner.subprocess.run
    test_runner.subprocess.run = _fake_run
    try:
        readiness = test_runner._ready_slots([fail, boom], existing=set())
    finally:
        test_runner.subprocess.run = real_run

    check("a failing createdb is attempted", sorted(calls) == [fail, boom], str(calls))
    check(
        "both are reported FAILED and neither serves",
        sorted(r.name for r in readiness.failed) == [fail, boom]
        and all(r.state is SlotState.FAILED for r in readiness.failed)
        and not readiness.serving,
        str(readiness),
    )
    message = str(test_runner.RunRefused(readiness.failed))
    check(
        "the refusal names every slot and what stopped it",
        fail in message
        and boom in message
        and "permission denied" in message
        and "createdb unavailable" in message
        and "No file ran" in message,
        message,
    )


def _check_timeout_is_not_reported_as_a_signal() -> None:
    """A file the runner stopped at its budget is filed as a TIMEOUT.

    The runner records a timed-out file with the marker return code -1, and the
    transcript used to decode every negative code as a signal: the file read
    "Exit code: -1 (SIGHUP)", and a file that was merely still working at its
    budget was reported onward as killed by a signal nothing had sent.
    """
    from hyperdjango import test_runner

    blob = test_runner._output_blob(
        name="zz_budget",
        cmd=["python", "zz_budget.py"],
        returncode=-1,
        elapsed_ms=180_000.0,
        passed=0,
        failed=1,
        stdout_s="",
        stderr_s="",
        timed_out_after_s=180.0,
    )
    check(
        "a timed-out file is filed as a TIMEOUT at its budget, not as a signal",
        "TIMEOUT" in blob and "180s budget" in blob and "SIGHUP" not in blob,
        blob[:400],
    )
    killed = test_runner._output_blob(
        name="zz_killed",
        cmd=["python", "zz_killed.py"],
        returncode=-9,
        elapsed_ms=10.0,
        passed=0,
        failed=1,
        stdout_s="",
        stderr_s="",
    )
    check(
        "a file that died of a signal is still named by it",
        "(SIGKILL)" in killed and "TIMEOUT" not in killed,
        killed[:400],
    )


def _check_orphan_reaper() -> None:
    """Only databases owned by a DEAD runner are reclaimed.

    Test databases carry their runner's pid, and the reaper exists because
    abandoned ones make every later `CREATE DATABASE` slower. It must never
    touch a suite running concurrently in another shell — those databases are
    in active use and their pid is alive.
    """
    import os

    from hyperdjango import test_runner

    live = os.getpid()
    dead = 2**21  # above pid_max on every supported platform: never a process
    catalog = "\n".join(
        [
            "postgres",
            "hyperdjango_test",  # the shared database is not a per-run one
            f"hd_t1_{live}",  # this process
            f"hd_e2e_orgs_{live}",
            f"hd_t7_{dead}",  # abandoned
            f"hd_e2e_hypernews_{dead}",
            "hd_t9_notapid",  # unparseable: left alone
        ]
    )

    dropped: list[str] = []

    def _fake_run(cmd, **_kwargs):
        if cmd[0] == "psql":
            sql = cmd[-2] if len(cmd) >= 2 else ""
            # Two questions, two answers: the catalog, then who is connected.
            # Nothing is connected here, so liveness is decided purely by the
            # pid in the name — which is what this test is about.
            if "pg_stat_activity" in sql:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return subprocess.CompletedProcess(cmd, 0, catalog, "")
        dropped.append(cmd[-1])
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    real_run = test_runner.subprocess.run
    test_runner.subprocess.run = _fake_run
    try:
        reaped = test_runner.reap_orphaned_test_dbs()
    finally:
        test_runner.subprocess.run = real_run

    check("only dead runners' databases are reaped", reaped == 2, f"reaped={reaped}")
    check(
        "a live runner's databases are untouched",
        not any(str(live) in name for name in dropped),
        str(dropped),
    )
    check(
        "non-test databases are untouched",
        not any(name in ("postgres", "hyperdjango_test") for name in dropped),
        str(dropped),
    )
    check(
        "an unparseable name is left alone",
        "hd_t9_notapid" not in dropped,
        str(dropped),
    )


# ── E2E database model ───────────────────────────────────────────────────────


def _classify_source(*lines: str) -> object:
    """Classify a throwaway test file made of the given source lines."""
    probes = stub_scripts_dir("runner_cli_classify")
    probes.mkdir(parents=True, exist_ok=True)
    path = probes / "test_zz_runner_cli_e2e_probe.py"
    path.write_text("\n".join(lines) + "\n")
    try:
        return classify_test(path)
    finally:
        shutil.rmtree(probes.parent, ignore_errors=True)


def _check_e2e_database_model() -> None:
    """Every e2e file owns a database unless it declares otherwise."""
    kind_marker = "# hyper-" + "test: e2e"
    db_marker = "# hyper-" + "test-db: "

    plain = _classify_source(kind_marker)
    check(
        "undeclared e2e gets its own database",
        plain.app_db == "isolated:test_zz_runner_cli_e2e_probe",
        plain.app_db,
    )

    explicit = _classify_source(kind_marker, db_marker + "isolated")
    check(
        "explicit 'isolated' matches the default",
        explicit.app_db == plain.app_db,
        explicit.app_db,
    )

    shared = _classify_source(kind_marker, db_marker + "shared")
    check(
        "declared 'shared' takes the ambient database",
        shared.app_db == "shared" and not shared.app_db.startswith("isolated:"),
        shared.app_db,
    )

    grouped = _classify_source(kind_marker, db_marker + "group:mesh")
    check(
        "declared group shares one fresh database",
        grouped.app_db == "isolated:mesh",
        grouped.app_db,
    )

    # A file's contents must never decide its database — naming a service in a
    # string is how unrelated suites used to land on the same tables.
    mentions = _classify_source(kind_marker, 'APP = "services.hypernews.app:app"')
    check(
        "contents do not reassign the database",
        mentions.app_db == plain.app_db,
        mentions.app_db,
    )

    for bad in ("bogus", "group:"):
        try:
            _classify_source(kind_marker, db_marker + bad)
            check(f"invalid db marker {bad!r} rejected", False, "no error raised")
        except ValueError as exc:
            check(f"invalid db marker {bad!r} rejected", "hyper-test-db" in str(exc))

    try:
        _classify_source("# hyper-" + "test: unit", db_marker + "shared")
        check("db marker on a non-e2e kind rejected", False, "no error raised")
    except ValueError as exc:
        check("db marker on a non-e2e kind rejected", "only to kind 'e2e'" in str(exc))

    # Group schema names must stay inside PostgreSQL's identifier limit, or two
    # long group tags truncate onto ONE schema and the isolation is a fiction.
    long_a = e2e_schema_name("test_e2e_" + "a" * 80 + "_alpha")
    long_b = e2e_schema_name("test_e2e_" + "a" * 80 + "_beta")
    check("long group names stay within 63 bytes", len(long_a) <= 63, long_a)
    check("long group names stay distinct", long_a != long_b, f"{long_a} {long_b}")


def _check_app_runner_forwards_database() -> None:
    """AppRunner hands its child the database the test process resolved."""
    import json

    from hyperdjango.conf import resolve_database_url
    from hyperdjango.testkit.e2e import AppRunner

    work = scratch_dir("runner_cli_echo_db")
    work.mkdir(parents=True, exist_ok=True)
    fixture = work / "_zz_runner_cli_echo_db.py"
    fixture.write_text(
        "import json, sys\n"
        f"sys.path.insert(0, {str(_PROJECT)!r})\n"
        "from hyperdjango.conf import resolve_database_url\n"
        'print(json.dumps({"url": resolve_database_url()}), flush=True)\n'
    )
    # Name the database the way an e2e test does when it does NOT come from the
    # environment at all — `HyperApp(database=...)`, the constructor bridge that
    # outranks every env var. This is precisely the case a plain environment
    # clone loses, so it is the case worth asserting.
    from hyperdjango import HyperApp

    expected = "postgres://localhost/zz_runner_cli_expected"
    HyperApp(title="runner-cli-db-probe", database=expected)
    check(
        "test process resolves the app's database",
        resolve_database_url() == expected,
        resolve_database_url(),
    )

    try:
        # Drive the env-assembly the child would see, without paying for a real
        # server boot: the contract under test is which locator reaches the
        # subprocess, and the app itself resolves it with the same authority.
        runner = AppRunner("services.hello.app:app", port=0)
        child_env = _app_runner_child_env(runner)
        check(
            "AppRunner forwards the resolved URL",
            child_env.get("HYPER_DATABASE_URL") == expected,
            f"{child_env.get('HYPER_DATABASE_URL')!r} != {expected!r}",
        )

        # The child resolving that env must reach the same database.
        proc = subprocess.run(
            [sys.executable, str(fixture)],
            cwd=_PROJECT,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        echoed = json.loads(proc.stdout.strip().splitlines()[-1])["url"]
        check("child resolves the same database", echoed == expected, echoed)

        # An explicit caller override still wins, and is not shadowed by an
        # inherited HYPER_DATABASE_URL of higher precedence.
        override = "postgres://localhost/zz_runner_cli_override"
        pinned = _app_runner_child_env(
            AppRunner("services.hello.app:app", port=0, env={"DATABASE_URL": override})
        )
        check(
            "caller override is not shadowed",
            pinned.get("DATABASE_URL") == override
            and "HYPER_DATABASE_URL" not in pinned,
            str(pinned.get("HYPER_DATABASE_URL")),
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _app_runner_child_env(runner) -> dict[str, str]:
    """The environment ``runner`` would hand its server subprocess.

    Captured by starting the runner with the subprocess launch stubbed out —
    the env assembly is the behavior under test, and booting a real server to
    read three variables back would make this a slow e2e test instead of a
    fast assertion about one rule.
    """
    import subprocess as _sp

    from hyperdjango.testkit import e2e as e2e_mod

    captured: dict[str, str] = {}
    real_popen = _sp.Popen

    def _capture_popen(cmd, **kwargs):
        # AppRunner.start() also shells out to free a stale port before it
        # launches anything; only the launch carries an explicit env.
        if "env" not in kwargs:
            return real_popen(cmd, **kwargs)
        captured.update(kwargs["env"])
        raise _StopLaunch

    e2e_mod.subprocess.Popen = _capture_popen
    try:
        runner.start()
    except _StopLaunch:
        pass
    finally:
        e2e_mod.subprocess.Popen = real_popen
    return captured


class _StopLaunch(Exception):
    """Raised by the capture stub once the child environment is in hand."""


if __name__ == "__main__":
    run_main(main)
