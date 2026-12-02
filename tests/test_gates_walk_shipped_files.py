"""Gate: every tree-scanning gate walks what the repository ships.

A gate judges the repository, and the repository is what git counts -- not
whatever a developer's checkout holds. Walking a directory with ``rglob``
judged a ``.venv`` someone created inside a service (``uv run`` from
there): one gate reported 22 sites in third-party packages and took 47 s.
So the gates in ``tests/`` read their files through
``_treescan.shipped(base, pattern)`` (answered from ``git ls-files``, never
from a walk), and the ``scripts/check_*.py`` scanners -- whose roots are
whatever they are handed, a planted scratch tree in their own tests included
-- through ``_treescan.tree_files``, which is ``shipped`` inside the
repository.

This refuses a ``.rglob(`` in either tree. A walk that is genuinely of
something else says why on the line: ``# rglob-ok: <why>``.
"""

# hyper-test-scans: scratch

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped, tree_files  # noqa: E402

_RGLOB = re.compile(r"\.rglob\(")
_MARKER = "# rglob-ok:"


def _gate_files() -> list[Path]:
    return [
        *shipped(REPO_ROOT / "tests", "*.py"),
        *shipped(REPO_ROOT / "scripts", "check_*.py"),
    ]


def _offenders() -> list[str]:
    found: list[str] = []
    for path in _gate_files():
        if path == Path(__file__).resolve():
            continue
        text = read_source(path)
        if text is None:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _RGLOB.search(line) and _MARKER not in line:
                found.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {line.strip()}")
    return found


def test_gates_walk_what_the_repository_ships() -> None:
    found = _offenders()
    assert not found, (
        "a gate walks a directory instead of the files the repository ships; "
        "use _treescan.shipped (tests/) or _treescan.tree_files (a check_* "
        "scanner), or say why on the line with `# rglob-ok:`:\n  " + "\n  ".join(found)
    )


def test_shipped_answers_from_git() -> None:
    here = shipped(REPO_ROOT / "scripts", "_treescan.py")
    assert here == [(REPO_ROOT / "scripts" / "_treescan.py").resolve()]
    assert all(".venv" not in p.parts for p in shipped(REPO_ROOT / "services", "*.py"))


def test_shipped_refuses_what_it_cannot_answer(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not in the repository"):
        shipped(tmp_path, "*.py")
    with pytest.raises(ValueError, match="not a directory"):
        shipped(REPO_ROOT / "no_such_directory_here", "*.py")
    with pytest.raises(ValueError, match="file-name pattern"):
        shipped(REPO_ROOT / "scripts", "sub/*.py")


def test_tree_files_walks_a_scratch_tree(tmp_path: Path) -> None:
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "a.py").write_text("x = 1\n")
    (tmp_path / "b.txt").write_text("")
    assert tree_files(tmp_path, "*.py") == [tmp_path / "pkg" / "a.py"]
    assert tree_files(REPO_ROOT / "scripts", "_treescan.py") == shipped(
        REPO_ROOT / "scripts", "_treescan.py"
    )


def test_the_detector_sees_both_shapes() -> None:
    assert _RGLOB.search("for p in sorted(root" + ".rglob('*.py')):")
    assert _MARKER in "x = tmp" + ".rglob('*')  # rglob-ok: a scratch tree"
