"""Contract tests for `hyper-test <pattern>` selection.

A pattern is a substring test, so a name whose word separators differ from the
caller's spelling selects nothing — and the runner used to say so only when
EVERY pattern missed. `hyper-test rest freethreading` ran the REST suites,
reported them green, and never mentioned that the second pattern had matched no
file at all: anyone following a brief verbatim would record free-threading
coverage that never ran.

These tests pin the per-pattern rule and the near-miss suggestion that makes the
failure actionable, plus the two shapes that must stay unaffected — a bare
no-argument run and `--list`.
"""

# hyper-test-scans: tests/test_*.py services/pyjobby/pyjobby_tests/test_*.py

import subprocess
import sys
from pathlib import Path

import pytest

from hyperdjango.test_runner import (
    _PYTEST_DIRS,
    _SUBDIR_PYTEST_SUITES,
    PYTEST_SUITES,
    PytestSuite,
    _pytest_file_directives,
    _selected_suites,
    classify_test,
    near_miss_names,
    script_selected,
    unmatched_patterns,
)

_ROOT = Path(__file__).resolve().parents[2]

_STEMS = ["test_rest", "test_free_threading_stress", "test_orm_relations"]
_SUITES = ["pytest:standalone", "pytest:db"]


def test_a_pattern_that_selects_something_is_not_reported():
    assert unmatched_patterns(["rest"], _STEMS, _SUITES) == []
    assert unmatched_patterns(["pytest:db"], _STEMS, _SUITES) == []


def test_each_pattern_is_judged_on_its_own():
    """The defect: one good pattern used to excuse every bad one."""
    assert unmatched_patterns(["rest", "freethreading"], _STEMS, _SUITES) == [
        "freethreading"
    ]
    assert unmatched_patterns(["nope", "alsonope"], _STEMS, _SUITES) == [
        "nope",
        "alsonope",
    ]


def test_no_patterns_selects_everything():
    """A bare `hyper-test` asks for the whole suite and must stay unaffected."""
    assert unmatched_patterns([], _STEMS, _SUITES) == []


def test_near_miss_ignores_word_separators():
    """The exact mistake this catches: underscores the caller did not type."""
    assert "test_free_threading_stress" in near_miss_names("freethreading", _STEMS)
    assert "test_orm_relations" in near_miss_names("ormrelations", _STEMS)


def test_near_miss_handles_a_plain_typo():
    assert "test_rest" in near_miss_names("rets", _STEMS)


def test_near_miss_offers_nothing_for_an_unrelated_word():
    assert near_miss_names("zzzzqqqq", _STEMS) == []


_HYPER_TEST = Path(sys.executable).parent / "hyper-test"


def _run(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(_HYPER_TEST), *args, "--no-log"],
        cwd=_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


# The live-runner cases need a pattern that selects NOTHING yet near-misses a
# script. Plain `freethreading` no longer qualifies: every pytest file is its own
# job, and `pytest:standalone:test_auth_freethreading_regressions` contains it.
def test_the_runner_exits_non_zero_and_names_the_pattern():
    result = _run("freethreadingstress")
    assert result.returncode != 0, result.stdout
    combined = result.stdout + result.stderr
    assert "freethreadingstress" in combined, combined
    assert "test_free_threading_stress" in combined, combined


def test_a_matching_sibling_does_not_rescue_the_run():
    result = _run("shortcuts", "freethreadingstress")
    assert result.returncode != 0, result.stdout
    assert "freethreadingstress" in result.stdout + result.stderr


def test_list_mode_is_unaffected():
    result = _run("--list")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "test_free_threading_stress" in result.stdout


def test_the_root_gate_tests_are_reachable_from_the_runner():
    """The hygiene gates at tests/ root belonged to no suite and never ran.

    `hyper-test` is the documented way to run the suite, so a gate it does not
    collect is a gate nobody enforces. Every `test_*.py` at the root of tests/
    is its own `pytest:gates:<stem>` job, read from the directory, and no
    subdirectory suite's file is among them, so nothing is collected twice.
    """
    gates = {s.path for s in PYTEST_SUITES if s.name.startswith("pytest:gates:")}
    on_disk = {f"tests/{p.name}" for p in (_ROOT / "tests").glob("test_*.py")}
    assert gates == on_disk
    assert "tests/test_error_contract.py" in gates
    subdirs = {d.path for d in _PYTEST_DIRS}
    assert not any(g.startswith(tuple(f"{d}/" for d in subdirs)) for g in gates)


def test_every_subdirectory_file_is_its_own_job():
    """A directory run as ONE pytest process ran its files in sequence behind
    one timeout, so its time was the sum of its files' and it was killed once
    that sum passed the budget. Each file is its own job; the directory label
    still selects all of them as a pattern."""
    for d in _PYTEST_DIRS:
        found = (
            # rglob-ok: mirrors the runner's own discovery of a recursive test dir
            (_ROOT / d.path).rglob("test_*.py")  # rglob-ok: as above
            if d.recursive
            else ((_ROOT / d.path).glob("test_*.py"))
        )
        on_disk = {p.relative_to(_ROOT).as_posix() for p in found}
        jobs = {
            s.path for s in _SUBDIR_PYTEST_SUITES if s.path.startswith(f"{d.path}/")
        }
        assert jobs == on_disk, d.label
        selected = {s.path for s in PYTEST_SUITES if f"pytest:{d.label}" in s.name}
        assert selected == on_disk, d.label


def test_the_database_directory_is_given_provisioned_tables():
    """Every tests/test_db file is scheduled as owning tables the runner
    provisions, and a file that declares a whole database gets one."""
    db_jobs = [s for s in _SUBDIR_PYTEST_SUITES if s.name.startswith("pytest:db:")]
    assert db_jobs
    assert all(s.owns_db for s in db_jobs)
    by_stem = {s.name.removeprefix("pytest:db:"): s for s in db_jobs}
    assert by_stem["test_django_migrate"].isolation == "database"
    assert by_stem["test_transactions"].isolation == ""
    # Only a directory DECLARED as owning tables gets them provisioned: the
    # gates and every other directory run without a database of their own.
    owning = tuple(f"pytest:{d.label}:" for d in _PYTEST_DIRS if d.owns_db)
    assert not any(s.owns_db for s in PYTEST_SUITES if not s.name.startswith(owning))
    assert all(s.owns_db for s in _SUBDIR_PYTEST_SUITES if s.name.startswith(owning))


_PLAIN = PytestSuite(name="pytest:pyjobby:test_bench", path="b.py", in_full_run=False)
_OPT_IN = PytestSuite(
    name="pytest:pyjobby:ops_test_disruptive",
    path="d.py",
    in_full_run=False,
    opt_in_marker="disruptive",
)
_GATE = PytestSuite(name="pytest:gates:test_x", path="g.py")


def test_an_opt_in_file_runs_only_when_named_exactly():
    """A file of opt-in tests (one restarts the host's PostgreSQL) never
    joins a broad pattern or a full run, where pytest would deselect every
    test in it and report a run of nothing; naming it runs it."""
    suites = [_PLAIN, _OPT_IN, _GATE]
    assert _selected_suites(suites, ["pyjobby"]) == [_PLAIN]
    assert _selected_suites(suites, ["ops_test_disruptive"]) == []
    assert _selected_suites(suites, ["pytest:pyjobby:ops_test_disruptive"]) == [_OPT_IN]
    assert _selected_suites(suites, []) == [_GATE]


def test_the_shipped_opt_in_files_declare_their_marker():
    by_name = {s.name: s for s in PYTEST_SUITES}
    assert by_name["pytest:pyjobby:ops_test_disruptive"].opt_in_marker == "disruptive"
    assert by_name["pytest:pyjobby:ops_test_soak"].opt_in_marker == "soak"
    assert by_name["pytest:pyjobby:ops_test_soak"].timeout_seconds == 900


def test_a_pytest_file_declares_its_timeout_and_opt_in(tmp_path: Path):
    path = tmp_path / "test_long.py"
    path.write_text(
        "# hyper-test-timeout: 420\n# hyper-test-opt-in: soak\n"
        "# hyper-test-isolation: database\n"
    )
    directives = _pytest_file_directives(path, owns_db=True)
    assert (directives.timeout, directives.opt_in_marker, directives.isolation) == (
        420,
        "soak",
        "database",
    )
    # isolation means nothing to a file that owns no database
    assert _pytest_file_directives(path, owns_db=False).isolation == ""


@pytest.mark.parametrize(
    "line",
    [
        "# hyper-test-timeout: 0",
        "# hyper-test-timeout: 3m",
        "# hyper-test-timeout: ²",
        "# hyper-test-timeout:",
        "# hyper-test-opt-in: not-a-marker",
        "# hyper-test-opt-in:",
    ],
)
def test_a_malformed_directive_is_refused_by_name(tmp_path: Path, line: str):
    path = tmp_path / "test_bad.py"
    path.write_text(line + "\n")
    with pytest.raises(ValueError, match="test_bad.py: invalid"):
        _pytest_file_directives(path, owns_db=False)


def test_a_pytest_file_declares_its_concurrency(tmp_path: Path):
    path = tmp_path / "test_measures.py"
    path.write_text("# hyper-test-concurrency: exclusive\n")
    assert _pytest_file_directives(path, owns_db=False).concurrency == "exclusive"
    path.write_text("# hyper-test-concurrency: sometimes\n")
    with pytest.raises(ValueError, match="test_measures.py: invalid"):
        _pytest_file_directives(path, owns_db=False)


def test_the_throughput_file_runs_alone():
    by_name = {s.name: s for s in PYTEST_SUITES}
    suite = by_name["pytest:pyjobby:test_performance_benchmarks"]
    assert (suite.opt_in_marker, suite.concurrency) == ("performance", "exclusive")


def test_an_opt_in_script_runs_only_when_named_exactly():
    """The scripts' twin of the pytest opt-in: a ten-minute soak whose name
    contains ``hyperpager`` must not start because someone ran the HyperPager
    tests, nor in a full run; naming it, with or without ``test_``, runs it."""
    stem = "test_hyperpager_soak"
    assert script_selected(stem, "soak", ["hyperpager"]) is False
    assert script_selected(stem, "soak", []) is False
    assert script_selected(stem, "soak", ["hyperpager_soak"]) is True
    assert script_selected(stem, "soak", [stem]) is True
    assert script_selected("test_hyperpager_drills", "", ["hyperpager"]) is True


def test_a_script_declares_its_opt_in(tmp_path: Path):
    path = tmp_path / "test_soaks.py"
    path.write_text("# hyper-test: unit\n# hyper-test-opt-in: soak\n")
    assert classify_test(path).opt_in == "soak"
    path.write_text("# hyper-test: unit\n")
    assert classify_test(path).opt_in == ""
    path.write_text("# hyper-test: unit\n# hyper-test-opt-in: not-a-word\n")
    with pytest.raises(ValueError, match="test_soaks.py: invalid"):
        classify_test(path)


def test_the_shipped_soak_script_is_opt_in():
    soak = _ROOT / "scripts" / "test_hyperpager_soak.py"
    assert classify_test(soak).opt_in == "soak"
