# hyper-test: unit
"""scripts/flatten_release.py: next becomes a one-commit main, safely.

Every check runs on throwaway git repositories (a development branch with a
history, a one-commit release branch, a bare "public" remote):

- the release is ONE root commit whose tree is exactly the source's, however
  long the source's history; the old main is kept as a backup ref and can be
  restored;
- nothing to release (same tree) is refused unless --allow-same;
- with main checked out it refuses, and the working tree is untouched;
- the move is a compare-and-swap: a main that moved after planning is not
  overwritten;
- --push force-pushes leased against the remote's current main: it replaces
  a main the remote still holds, and refuses when someone else pushed since;
- a first release (no main yet) works.

Peak RSS: ~60 MB (git subprocesses, a handful of tiny commits).

Run: uv run hyper-test flatten_release
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from flatten_release import (  # noqa: E402
    FlattenRefused,
    apply_release,
    git,
    plan_release,
    push_release,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: A fixed instant for backup-ref names (the plan takes ``now`` as an argument).
NOW = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
#: Commits on the development branch: enough that a squash by rebase would
#: have work to do, few enough to stay small.
HISTORY = 12


def _repo(root: Path) -> Path:
    repo = root / "work"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "next")
    git(repo, "config", "user.name", "Release Test")
    git(repo, "config", "user.email", "release@test.invalid")
    git(repo, "config", "commit.gpgsign", "false")
    for n in range(HISTORY):
        (repo / f"f{n % 4}.txt").write_text(f"line {n}\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"dev {n}")
    # A one-commit main from an early state, as the public branch looks.
    git(repo, "checkout", "-q", "--orphan", "main", "next~6")
    git(repo, "commit", "-q", "-m", "Release hyperdjango")
    git(repo, "checkout", "-q", "next")
    return repo


def _bare_remote(root: Path, repo: Path) -> Path:
    remote = root / "public.git"
    # -b main: the bare remote's HEAD names main, so a clone checks it out
    # whatever the host's init.defaultBranch is (CI's is master).
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True
    )
    git(repo, "remote", "add", "public", str(remote))
    git(repo, "push", "-q", "public", "main:main")
    return remote


def test_release_is_one_commit_with_the_source_tree(root: Path) -> None:
    repo = _repo(root)
    old_main = git(repo, "rev-parse", "main")
    plan = plan_release(
        repo,
        source="next",
        target="main",
        message="Release hyperdjango",
        allow_same=False,
        now=NOW,
    )
    result = apply_release(repo, plan)
    check(
        "main is one root commit carrying next's exact tree",
        git(repo, "rev-list", "--count", "main") == "1"
        and git(repo, "rev-parse", "main^{tree}")
        == git(repo, "rev-parse", "next^{tree}")
        and git(repo, "log", "-1", "--format=%P", "main") == "",
        result.diffstat,
    )
    check(
        "the old main is kept as a backup ref, and restoring it works",
        plan.backup_ref is not None
        and git(repo, "rev-parse", plan.backup_ref) == old_main,
        str(plan.backup_ref),
    )
    check(
        "next's history is untouched",
        git(repo, "rev-list", "--count", "next") == str(HISTORY),
    )
    try:
        plan_release(
            repo,
            source="next",
            target="main",
            message="Release hyperdjango",
            allow_same=False,
            now=NOW,
        )
        refused = ""
    except FlattenRefused as exc:
        refused = str(exc)
    check("releasing the same tree again is refused", "nothing to" in refused, refused)
    # --allow-same is not refused. A commit is deterministic (same tree,
    # message, author and committer second -> same hash), so a re-release
    # with a new message is how a distinct commit is asked for.
    again = plan_release(
        repo,
        source="next",
        target="main",
        message="Release hyperdjango (re-issued)",
        allow_same=True,
        now=NOW.replace(minute=1),
    )
    reissued = apply_release(repo, again)
    check(
        "--allow-same releases the same tree again, as one root commit",
        reissued.new_target != result.new_target
        and git(repo, "rev-list", "--count", "main") == "1"
        and git(repo, "rev-parse", "main^{tree}")
        == git(repo, "rev-parse", "next^{tree}"),
    )


def test_checked_out_main_is_refused(root: Path) -> None:
    repo = _repo(root)
    git(repo, "checkout", "-q", "main")
    (repo / "scratch.txt").write_text("uncommitted\n")
    try:
        plan_release(
            repo, source="next", target="main", message="r", allow_same=False, now=NOW
        )
        refused = ""
    except FlattenRefused as exc:
        refused = str(exc)
    check(
        "with main checked out the release is refused and the working tree untouched",
        "checked out" in refused
        and (repo / "scratch.txt").read_text() == "uncommitted\n",
        refused,
    )


def test_compare_and_swap(root: Path) -> None:
    repo = _repo(root)
    plan = plan_release(
        repo, source="next", target="main", message="r", allow_same=False, now=NOW
    )
    # Someone moves main after the plan was made.
    git(repo, "update-ref", "refs/heads/main", git(repo, "rev-parse", "next~2"))
    moved = git(repo, "rev-parse", "main")
    try:
        apply_release(repo, plan)
        refused = ""
    except FlattenRefused as exc:
        refused = str(exc)
    check(
        "a main that moved after planning is not overwritten",
        refused != "" and git(repo, "rev-parse", "main") == moved,
        refused,
    )


def test_push_is_leased(root: Path) -> None:
    repo = _repo(root)
    remote = _bare_remote(root, repo)
    plan = plan_release(
        repo, source="next", target="main", message="r", allow_same=False, now=NOW
    )
    result = apply_release(repo, plan)
    push_release(repo, "public", "main")
    check(
        "--push replaces the main the remote held",
        git(remote, "rev-parse", "main") == result.new_target,
    )
    # Someone else pushes a different main to the remote.
    other = root / "other"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@test.invalid")
    git(other, "config", "commit.gpgsign", "false")
    (other / "theirs.txt").write_text("theirs\n")
    git(other, "add", "-A")
    git(other, "commit", "-q", "-m", "theirs")
    git(other, "push", "-q", "origin", "main")
    theirs = git(remote, "rev-parse", "main")
    # Our next moves on; we release again from a stale view of the remote.
    (repo / "f0.txt").write_text("newer\n")
    git(repo, "commit", "-q", "-am", "dev newer")
    apply_release(
        repo,
        plan_release(
            repo,
            source="next",
            target="main",
            message="r",
            allow_same=False,
            now=NOW.replace(minute=2),
        ),
    )
    stale_lease = f"--force-with-lease=refs/heads/main:{result.new_target}"
    pushed = subprocess.run(
        ["git", "-C", str(repo), "push", stale_lease, "public", "main:main"],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "a lease on what we last pushed refuses to overwrite someone else's main",
        pushed.returncode != 0 and git(remote, "rev-parse", "main") == theirs,
        pushed.stderr.strip()[-200:],
    )
    push_release(repo, "public", "main")
    check(
        "push_release leases on the remote's CURRENT main (read just before), "
        "so a deliberate release replaces it",
        git(remote, "rev-parse", "main") == git(repo, "rev-parse", "main"),
    )


def test_first_release(root: Path) -> None:
    repo = _repo(root)
    git(repo, "branch", "-D", "main")
    plan = plan_release(
        repo, source="next", target="main", message="r", allow_same=False, now=NOW
    )
    result = apply_release(repo, plan)
    check(
        "a first release (no main yet) creates it, with nothing to back up",
        plan.backup_ref is None
        and git(repo, "rev-list", "--count", "main") == "1"
        and result.diffstat == "first release",
    )


def run_tests() -> bool:
    for case in (
        test_release_is_one_commit_with_the_source_tree,
        test_checked_out_main_is_refused,
        test_compare_and_swap,
        test_push_is_leased,
        test_first_release,
    ):
        with tempfile.TemporaryDirectory() as root:
            case(Path(root))
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
