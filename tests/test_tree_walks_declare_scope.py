"""Gate: every tree walk in the test infrastructure has a known scope.

``hyper-test --affected`` selects a gate that walks the tree when a file its
walks cover changes (``hyperdjango/testkit/affected.py``). It places each walk
by evaluating the root it is handed — ``Path(__file__).resolve().parent.parent
/ root`` with ``root`` bound by ``for root in ("hyperdjango", "services")``,
or passed at the function's call sites — and a walk it cannot place is
invisible to the selection: a change inside it would select nothing, and the
gate would go unrun on exactly the change it exists to judge.

So a file under ``scripts/``, ``tests/``, ``hyperdjango/testkit/`` or a
service's ``*_tests/`` whose walk cannot be placed declares what it scans, in
a comment of its own::

    # hyper-test-scans: hyperdjango/*.py services/*.py

(``scratch`` when the unplaced walks are of temporary trees, logs or other
places outside the repository; ``library`` only for the walk libraries
themselves). This refuses an unplaced walk with no declaration, a declaration
naming a path the repository does not have, and ``library`` anywhere else.
"""

# hyper-test-scans: scripts/*.py tests/*.py hyperdjango/testkit/*.py services/*.py

from __future__ import annotations

from pathlib import Path

from hyperdjango.testkit.affected import RepoGraph

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_every_walk_is_placed_or_declared() -> None:
    graph = RepoGraph.build(REPO_ROOT)
    unplaced = [
        f"{rel}:{walk.line}: {walk.call}" for rel, walk in graph.unplaced_walks()
    ]
    assert not unplaced, (
        "these walks have a root the scope evaluator cannot place and their "
        "file declares no scope — add `# hyper-test-scans: <paths>` (or "
        "`scratch` for walks outside the repository) on a line of its own:\n  "
        + "\n  ".join(unplaced)
    )


def test_declarations_name_real_paths() -> None:
    problems = RepoGraph.build(REPO_ROOT).declaration_problems()
    assert not problems, "\n".join(problems)
