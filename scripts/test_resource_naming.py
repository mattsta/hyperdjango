"""Tests for ``hyperdjango.testkit.naming`` — the names a test run gives the
resources it creates, and the rule that keeps tests from spelling their own.

A database name or a scratch directory written into a test is shared by every
run on the machine, and the sharing is silent until two runs overlap: one drops
the database the other is querying, or deletes the certificates the other is
loading. The run that reports the failure is never the run that caused it.

What these tests pin down:

1. A minted database name carries THIS process's pid, so a concurrent run of
   the same test gets a different database.
2. A minted name matches the pattern ``hyper-test --prune-dbs`` reclaims by —
   the mint and the matcher are one module, so an abandoned database is
   collected by the tool that already exists rather than by a second mechanism.
3. The pid-named shapes older runners made per run match that same pattern,
   and names from outside the scheme (a hand-spelled database, a `hyper
   service` database, a leased slot the runner resets and reuses) do not, so
   pruning stays confined to what a test run abandoned.
4. A stem is reduced to the pattern's character class, so a caller can pass a
   module path or an app spec without sanitizing it, and an empty stem is an
   error rather than a name that collides with every other empty one.
5. A scratch directory lives under the testkit's root and carries the pid too.
6. The gate flags a database dropped by literal name and a path built from a
   spelled-out scratch root, leaves a computed name and an annotated
   exception alone, and reports the whole suite clean.

The example sources below interpolate the scratch root rather than writing
it inline, so this file does not trip the rule while demonstrating it.

Usage:
    uv run hyper-test resource_naming
"""

# hyper-test: unit
# hyper-test-scans: scripts/test_*.py tests/test_*.py services/pyjobby/pyjobby_tests/

import os
import pathlib
import subprocess
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import check_global_test_resources as gate  # noqa: E402

from hyperdjango.testkit import (  # noqa: E402
    SCRATCH_ROOT,
    TEST_DB_NAME_RE,
    check,
    finish,
    normalize_stem,
    run_main,
    scratch_dir,
    unique_db_name,
)
from hyperdjango.testkit.dbslots import slot_db_name  # noqa: E402

# Re-running THIS file under this variable makes it print the two names it
# would use and exit, so "a different process gets a different name" is proved
# by a second process rather than asserted about getpid().
CHILD_ENV = "HYPER_RESOURCE_NAMING_CHILD"

#: The scratch root as a value, so the example sources below can contain it
#: without this file itself spelling it out — which the rule would flag.
ROOT_SEGMENT = SCRATCH_ROOT.name


def test_a_minted_name_belongs_to_this_process() -> None:
    print("\n=== a minted database name carries this process's pid ===")
    name = unique_db_name("introspect")
    match = TEST_DB_NAME_RE.match(name)
    check("the minted name is prunable", match is not None, name)
    check(
        "the pid the pruner reads is ours",
        match is not None and int(match.group(1)) == os.getpid(),
        name,
    )
    check(
        "the stem is visible in the name",
        "introspect" in name,
        name,
    )
    check(
        "minting twice in one process is stable",
        unique_db_name("introspect") == name,
    )


def test_another_process_gets_another_name() -> None:
    print("\n=== a concurrent run of the same test gets a different name ===")
    child = subprocess.run(
        [sys.executable, str(pathlib.Path(__file__).resolve())],
        capture_output=True,
        text=True,
        env={**os.environ, CHILD_ENV: "1"},
        timeout=60,
    )
    check("the child ran", child.returncode == 0, child.stderr[-400:])
    lines = child.stdout.split()
    check("the child reported both names", len(lines) == 2, child.stdout)
    if len(lines) != 2:
        return
    child_db, child_dir = lines
    check(
        "the child's database is not ours",
        child_db != unique_db_name("collide"),
        child_db,
    )
    check(
        "the child's scratch directory is not ours",
        child_dir != str(scratch_dir("collide")),
        child_dir,
    )
    check(
        "the child's database is prunable too",
        TEST_DB_NAME_RE.match(child_db) is not None,
        child_db,
    )
    check(
        "both names keep the stem, so a human can tell what left one behind",
        "collide" in child_db and "collide" in child_dir,
        f"{child_db} {child_dir}",
    )


def test_the_runner_shapes_share_the_pattern() -> None:
    print("\n=== every pid-named shape answers to one pattern ===")
    # The per-run shapes older runners left behind are still reclaimed.
    for name, pid in (
        ("hd_run_43362", 43362),
        ("hd_t12_43362", 43362),
        ("hd_e2e_blog_platform_10672", 10672),
        ("hd_e2e_bookstore_1", 1),
        (unique_db_name("shape"), os.getpid()),
    ):
        match = TEST_DB_NAME_RE.match(name)
        check(
            f"{name} is prunable by its own pid",
            match is not None and int(match.group(1)) == pid,
            name,
        )

    for foreign in (
        "hyperdjango_introspect_test",  # the shape this scheme replaces
        "hyperdjango_test",  # the declared shared database
        "hd_service_notes",  # a `hyper service` database
        "hd_t12",  # runner shape without its pid
        slot_db_name("0a1b2c", 4),  # a leased slot: reset and reused, never pruned
        "postgres",
    ):
        check(
            f"{foreign} is never a prune candidate",
            TEST_DB_NAME_RE.match(foreign) is None,
        )


def test_a_stem_is_reduced_to_the_pattern() -> None:
    print("\n=== a stem is normalized rather than trusted ===")
    check("case folds", normalize_stem("Introspect") == "introspect")
    check("a dotted path is usable", normalize_stem("tests.test_db") == "tests_test_db")
    check("punctuation collapses", normalize_stem("a--b__c") == "a_b__c")
    check("surrounding junk is trimmed", normalize_stem("  -x-  ") == "x")

    for hostile in ("Tests/Test DB", "a.b.c", "UPPER_CASE", "dashes-and spaces"):
        name = unique_db_name(hostile)
        check(
            f"a hostile stem still mints a prunable name ({hostile!r})",
            TEST_DB_NAME_RE.match(name) is not None,
            name,
        )

    for empty in ("", "   ", "---", "!!!"):
        raised = False
        try:
            normalize_stem(empty)
        except ValueError:
            raised = True
        check(f"an empty stem is refused ({empty!r})", raised)


def test_a_scratch_directory_is_private_to_the_process() -> None:
    print("\n=== a scratch directory is per-process, under the testkit root ===")
    path = scratch_dir("hypersecret_demo")
    check("it lives under the scratch root", path.parent == SCRATCH_ROOT)
    check("it carries the pid", path.name.endswith(f"_{os.getpid()}"), str(path))
    check("it carries the stem", path.name.startswith("hypersecret_demo"), str(path))
    check(
        "two stems do not share a directory",
        scratch_dir("a") != scratch_dir("b"),
    )
    check("asking does not create it", not path.exists() or path.is_dir())


def _violations(source: str) -> list[str]:
    return [str(v) for v in gate.check_source(source)]


def test_the_gate_flags_what_it_should() -> None:
    print("\n=== the gate flags a shared resource and spares a minted one ===")
    dropped = _violations(
        'subprocess.run(["dropdb", "--if-exists", "hyperdjango_introspect_test"])\n'
    )
    check("a literal dropdb target is flagged", len(dropped) == 1, str(dropped))

    check(
        "a computed dropdb target is not",
        not _violations('subprocess.run(["dropdb", "--if-exists", DB_NAME])\n'),
    )
    check(
        "createdb is not flagged — it destroys nothing",
        not _violations('subprocess.run(["createdb", "hyperdjango_test"])\n'),
    )
    check(
        "a literal DROP DATABASE statement is flagged",
        len(_violations('db.execute("DROP DATABASE hyperdjango_migrate_test")\n')) == 1,
    )
    check(
        "an interpolated DROP DATABASE is not",
        not _violations("db.execute(f'DROP DATABASE \"{name}\"')\n"),
    )
    check(
        "prose that mentions dropping a database is not",
        not _violations(
            'def f():\n    """Terminate connections and drop database."""\n'
        ),
    )

    spelled = _violations(f'DEMO_DIR = ROOT / "{ROOT_SEGMENT}" / "demo"\n')
    check("a spelled-out scratch path is flagged", len(spelled) == 1, str(spelled))
    check(
        "the minted one is not",
        not _violations('DEMO_DIR = scratch_dir("demo")\n'),
    )
    check(
        "a comment about the layout is not",
        not _violations(f"# fixtures live under {ROOT_SEGMENT}/<stem>_<pid>\n"),
    )
    check(
        "an annotated exception is not",
        not _violations(
            "# global-resource: this test is ABOUT the fixed name\n"
            'subprocess.run(["dropdb", "hyperdjango_introspect_test"])\n'
        ),
    )


def test_the_repo_is_clean_under_the_rule() -> None:
    print("\n=== no test in the repo names a global resource ===")
    root = pathlib.Path(__file__).resolve().parent.parent
    offenders: list[str] = []
    for folder in gate.TEST_TREES:
        for path in sorted((root / folder).rglob("test_*.py")):
            for violation in gate.check_file(path):
                offenders.append(f"{path.relative_to(root)}:{violation.lineno}")
    check("the whole suite is clean", not offenders, "; ".join(offenders[:5]))


def main() -> bool:
    test_a_minted_name_belongs_to_this_process()
    test_another_process_gets_another_name()
    test_the_runner_shapes_share_the_pattern()
    test_a_stem_is_reduced_to_the_pattern()
    test_a_scratch_directory_is_private_to_the_process()
    test_the_gate_flags_what_it_should()
    test_the_repo_is_clean_under_the_rule()
    return finish()


if __name__ == "__main__":
    if os.environ.get(CHILD_ENV) == "1":
        print(unique_db_name("collide"))
        print(scratch_dir("collide"))
        raise SystemExit(0)
    run_main(main)
