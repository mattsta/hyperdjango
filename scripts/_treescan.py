"""Reading a source file that another test may delete under the scanner.

Every tree-scanning gate walks ``scripts/`` and ``tests/`` while other test
files run, and some of those files create and delete scripts of their own —
the schema-isolation and extra-database detectors drive a nested runner on a
stub file under ``scripts/``. A gate that globs the tree and then reads each
path has a window in which the path is gone, and a gate that raises there
takes the whole check down with a file-not-found error instead of a verdict.

One reader, shared by every ``scripts/check_*.py``: a file that is gone by the
time it is read has nothing in it to judge. The gate in
``tests/test_gates_tolerate_vanished_files.py`` drives every ``check_file`` with
a path that does not exist and requires an empty answer, so a new gate cannot
regrow the window.
"""

# hyper-test-scans: library

from __future__ import annotations

import fnmatch
import pathlib
import subprocess


def read_source(path: pathlib.Path, *, errors: str = "replace") -> str | None:
    """The file's text, or ``None`` when the file no longer exists."""
    try:
        return path.read_text(encoding="utf-8", errors=errors)
    except FileNotFoundError:
        return None


def repo_files(root: pathlib.Path) -> frozenset[pathlib.Path]:
    """Every file git counts under ``root``: tracked, or new and not ignored.

    A gate judges what the repository ships. A developer's ignored scratch file
    (``scripts/*_trace.py`` and the like) is not in it, and a gate that globbed
    the tree failed on one. Paths come back absolute, so a caller filters its
    own glob by membership.
    """
    listed = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        capture_output=True,
        check=True,
        timeout=60,
    )
    return frozenset(
        (root / name).resolve()
        for name in listed.stdout.decode("utf-8").split("\0")
        if name
    )


#: The repository root: this module lives in ``scripts/``.
_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def shipped(base: pathlib.Path, pattern: str) -> list[pathlib.Path]:
    """The files under ``base`` whose name matches ``pattern`` that the
    repository ships (:func:`repo_files`), sorted -- a gate's ``rglob``.

    Read from git, never from a walk of the directory: a ``.venv`` a developer
    created inside a service (``uv run`` from there), a build directory, a
    ``node_modules`` are not in the repository, and a gate that walked into
    one judged third-party code (22 false findings in one gate) and took
    47 s doing it. ``pattern`` is a file-name pattern (``"*.py"``), matched
    against each file's name as ``rglob`` matches it.
    """
    if "/" in pattern:
        raise ValueError(f"shipped() takes a file-name pattern, got {pattern!r}")
    root = base.resolve()
    if not root.is_relative_to(_REPO_ROOT):
        raise ValueError(
            f"{base} is not in the repository; shipped() answers from git -- "
            f"a scanner given a scratch tree uses tree_files()"
        )
    if not root.is_dir():
        # A gate over a directory that is not there passes vacuously: say so.
        raise ValueError(f"{base} is not a directory of the repository")
    return sorted(
        path
        for path in repo_files(_REPO_ROOT)
        if path.is_relative_to(root) and fnmatch.fnmatchcase(path.name, pattern)
    )


def tree_files(base: pathlib.Path, pattern: str) -> list[pathlib.Path]:
    """A scanner's files under ``base``, wherever ``base`` is.

    Inside the repository, what it ships (:func:`shipped`); outside it -- the
    scratch tree a scanner's own test plants in a temporary directory --
    every match, sorted. For the ``scripts/check_*.py`` command-line
    scanners, whose roots are whatever they are handed.
    """
    if base.resolve().is_relative_to(_REPO_ROOT):
        return shipped(base, pattern)
    return sorted(base.rglob(pattern))
