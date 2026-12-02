"""Validation gate: no test may name a global resource for itself.

A database name or a fixture directory spelled out in a test is shared by every
run on the machine. Two of them — a full suite and a developer re-running one
file, or two worktrees — then drop each other's database and delete each
other's certificates, and the failure lands in whichever run was reading at the
time rather than the one that caused it.

The runner already names every database it hands out after the creating
process, and `hyper-test --prune-dbs` reclaims orphans by that pid.
``hyperdjango.testkit.unique_db_name`` and ``hyperdjango.testkit.scratch_dir``
put that scheme within reach of a test that needs a resource of its own.

See scripts/check_global_test_resources.py for the rule.
"""

# hyper-test-scans: scripts/test_*.py tests/test_*.py services/pyjobby/pyjobby_tests/

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import check_global_test_resources as gate  # noqa: E402
from _treescan import shipped  # noqa: E402

from hyperdjango.test_runner import TEST_TREES  # noqa: E402


def _all_violations() -> list[str]:
    out: list[str] = []
    for root in (_ROOT / tree for tree in TEST_TREES):
        for path in sorted(shipped(root, "test_*.py")):
            for violation in gate.check_file(path):
                out.append(f"{path.relative_to(_ROOT)}:{violation.lineno}: {violation}")
    return out


def test_no_globally_named_test_resources() -> None:
    violations = _all_violations()
    assert not violations, (
        f"{len(violations)} globally-named test resource(s). Mint a database "
        f"name with hyperdjango.testkit.unique_db_name and a fixture directory "
        f"with hyperdjango.testkit.scratch_dir, or annotate a genuine "
        f"exception with `# global-resource: <why>`:\n  " + "\n  ".join(violations)
    )
