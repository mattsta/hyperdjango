"""Validation gate: test database commands are bounded, and never per test.

The pytest database directory made its own databases — ``createdb``/``dropdb``
through ``subprocess.run`` with no timeout, several from function-scoped
fixtures so once per test — and under a loaded server its run grew past the
runner's budget until it was killed inside an unbounded ``dropdb``. The runner
now provisions every table-owning pytest file's tables; this gate keeps any
file from going back to making its own, and keeps every database command a
test runs as a subprocess bounded.

A drop is also a cost every OTHER file pays: ``DROP DATABASE`` forces an
immediate server-wide checkpoint, and nested runners' teardown drops issued
mid-suite stalled the whole cluster's I/O. So nothing in test code, the testkit
or the runner drops a database except through ``testkit.release_database``,
which defers to the running suite's ledger.

See scripts/check_test_database_calls.py for the rules.
"""

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

import check_test_database_calls as gate  # noqa: E402


def _reasons(source: str, *, pytest_file: bool = True) -> list[str]:
    return [v.reason for v in gate.check_source(source, pytest_file=pytest_file)]


def test_the_tree_has_no_unbounded_or_per_test_database_calls() -> None:
    violations = [
        f"{path.relative_to(_ROOT)}:{v.lineno}: {v}"
        for path in gate.scanned_files()
        for v in gate.check_file(path)
    ]
    assert not violations, (
        f"{len(violations)} database call(s) a test may not make as written:\n  "
        + "\n  ".join(violations)
    )


def test_the_teardown_that_hung_is_flagged() -> None:
    """The exact shape the run was killed in: a per-test fixture that creates
    and drops a database, neither call bounded."""
    source = (
        "import subprocess\n"
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def setup_db():\n"
        '    subprocess.run(["createdb", DB_NAME], capture_output=True)\n'
        "    yield\n"
        '    subprocess.run(["dropdb", "--if-exists", DB_NAME], capture_output=True)\n'
    )
    reasons = _reasons(source)
    assert any("fixture `setup_db`" in r for r in reasons), reasons
    assert sum("run with no timeout" in r for r in reasons) == 2, reasons
    assert any("pytest file creating a database" in r for r in reasons), reasons
    assert any("dropped directly" in r for r in reasons), reasons


def test_a_module_scoped_fixture_is_not_per_test_but_still_unbounded() -> None:
    source = (
        "import subprocess\n"
        "import pytest\n"
        '@pytest.fixture(scope="module")\n'
        "def db_pool():\n"
        '    subprocess.run(["createdb", name], capture_output=True)\n'
        "    yield\n"
    )
    reasons = _reasons(source)
    assert not any("fixture" in r for r in reasons), reasons
    assert any("run with no timeout" in r for r in reasons), reasons


def test_a_bounded_psql_in_a_script_passes() -> None:
    source = (
        "import subprocess\n"
        'subprocess.run(["psql", url, "-c", "select 1"], capture_output=True, timeout=10)\n'
    )
    assert _reasons(source, pytest_file=False) == []


def test_a_process_that_cannot_be_bounded_is_flagged() -> None:
    source = (
        "import asyncio, subprocess\n"
        'subprocess.Popen(["dropdb", name])\n'
        'asyncio.create_subprocess_exec("psql", "-c", "select 1")\n'
    )
    reasons = _reasons(source, pytest_file=False)
    assert sum("no timeout can bound it" in r for r in reasons) == 2, reasons
    assert sum("dropped directly" in r for r in reasons) == 1, reasons


def test_a_pytest_file_creating_a_database_in_sql_is_flagged() -> None:
    source = 'db.execute("CREATE DATABASE x")\n'
    assert _reasons(source) and not _reasons(source, pytest_file=False)


def test_every_spelling_of_a_direct_drop_is_flagged_in_a_script() -> None:
    """The three shapes a mid-run drop has taken in this tree: a native-driver
    statement (the autocreate test), a shell command string (the hyper setup
    test's teardown) and a bounded ``dropdb`` argv (the runner's own teardown,
    reached by a nested run)."""
    for source in (
        "await maint.execute(f'DROP DATABASE \"{name}\"')\n",
        'run_cmd(f"dropdb --force --if-exists {DB_NAME}")\n',
        'subprocess.run(["dropdb", "--if-exists", name], capture_output=True, timeout=30)\n',
    ):
        reasons = _reasons(source, pytest_file=False)
        assert any("dropped directly" in r for r in reasons), (source, reasons)


def test_prose_and_the_release_function_are_not_drops() -> None:
    source = (
        "def f():\n"
        '    """DROP DATABASE forces a checkpoint, so release instead."""\n'
        "    release_database(name)\n"
    )
    assert _reasons(source, pytest_file=False) == []


def test_the_runner_and_testkit_are_judged_but_the_release_module_is_not() -> None:
    scanned = {p.resolve() for p in gate.scanned_files()}
    assert (_ROOT / "hyperdjango" / "test_runner.py").resolve() in scanned
    assert (_ROOT / "hyperdjango" / "testkit" / "naming.py").resolve() in scanned
    assert (_ROOT / "hyperdjango" / "testkit" / "dbrelease.py").resolve() not in scanned


def test_a_justified_marker_excuses_the_call() -> None:
    source = (
        "import subprocess\n"
        "# test-database-call: this test is about createdb itself\n"
        'subprocess.Popen(["createdb", name])\n'
    )
    assert _reasons(source, pytest_file=False) == []
