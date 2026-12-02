"""Validation gate: psycopg is a benchmark comparison target, never a dependency.

The platform's PostgreSQL driver is the native one (pg.zig), and the Django
backend (``hyperdjango.db``) is built on Django's BASE backend classes with its
own DB-API module (``hyperdjango.db.dbapi``) and its own PEP 249 error
hierarchy (``hyperdjango.db.pgzig_connection``). psycopg exists in this
repository for one reason: the comparative benchmarks under ``scripts/bench_*``
measure pg.zig against it.

The rule this gate holds:

1. No module under ``hyperdjango/`` or ``services/`` imports psycopg, in any
   spelling (``import psycopg``, ``from psycopg...``, ``psycopg2``,
   ``psycopg_pool``), optionally or otherwise. Checked on the AST, so an import
   inside a ``try`` or a function is found too.
2. No file under those trees names psycopg at all — not in code, a string, a
   comment or a docstring, nor in a template or a document shipped with a
   service. Framework code that describes itself "as psycopg does" is how a
   dependency creeps back: the behaviour is this platform's own and is stated
   as such.
3. ``pyproject.toml`` lists psycopg in no dependency set except the
   ``benchmark-comparison`` group, so a plain ``uv sync`` (the dev group) does
   not install it and every suite runs without it.

The allowlist is EMPTY and may only shrink: an entry must name a file that
still offends, with the reason it has to.
"""

from __future__ import annotations

import ast
import re
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402

SCAN_DIRS = ("hyperdjango", "services")

# The one dependency group psycopg may appear in.
COMPARISON_GROUP = "benchmark-comparison"

_NAME = re.compile(r"psycopg", re.IGNORECASE)

# Suffixes that are not text (a compiled extension, an image); everything else
# a service or the framework ships is read.
_BINARY_SUFFIXES = frozenset(
    {
        ".so",
        ".dylib",
        ".pyd",
        ".pyc",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".ico",
        ".woff",
        ".woff2",
        ".ttf",
        ".otf",
        ".webp",
        ".gz",
        ".zip",
    }
)

# Files allowed to name psycopg, keyed by repo-relative path, each with the
# reason it must. Empty; an entry may only be removed.
_ALLOWED: dict[str, str] = {}


def _files() -> list[Path]:
    shipped = repo_files(REPO_ROOT)
    found: list[Path] = []
    for name in SCAN_DIRS:
        base = (REPO_ROOT / name).resolve()
        found.extend(
            sorted(
                path
                for path in shipped
                if path.is_relative_to(base)
                and path.suffix not in _BINARY_SUFFIXES
                and "__pycache__" not in path.parts
            )
        )
    return found


def _imported_modules(tree: ast.AST) -> list[tuple[int, str]]:
    names: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.append((node.lineno, node.module))
    return names


def _import_offenders() -> list[str]:
    found: list[str] = []
    for path in _files():
        if path.suffix != ".py":
            continue
        text = read_source(path)
        if text is None:
            continue  # a scratch file another test removed mid-scan
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _ALLOWED:
            continue
        for lineno, module in _imported_modules(ast.parse(text, filename=rel)):
            if _NAME.match(module.split(".", 1)[0]):
                found.append(f"{rel}:{lineno}: imports {module}")
    return found


def _name_offenders() -> list[str]:
    found: list[str] = []
    for path in _files():
        text = read_source(path)
        if text is None:
            continue
        rel = str(path.relative_to(REPO_ROOT))
        if rel in _ALLOWED:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _NAME.search(line):
                found.append(f"{rel}:{lineno}: {line.strip()[:120]}")
    return found


def _requirement_name(requirement: str) -> str:
    return re.split(r"[\s\[<>=!~;@]", requirement.strip(), maxsplit=1)[0]


def _pyproject_offenders() -> list[str]:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    sets: dict[str, list[str]] = {
        "project.dependencies": list(data["project"].get("dependencies", []))
    }
    for extra, reqs in data["project"].get("optional-dependencies", {}).items():
        sets[f"project.optional-dependencies.{extra}"] = list(reqs)
    for group, reqs in data.get("dependency-groups", {}).items():
        if group == COMPARISON_GROUP:
            continue
        sets[f"dependency-groups.{group}"] = [r for r in reqs if isinstance(r, str)]
    return [
        f"pyproject.toml [{where}]: {req}"
        for where, reqs in sets.items()
        for req in reqs
        if _NAME.search(_requirement_name(req))
    ]


def test_no_psycopg_import_in_framework_or_services():
    offenders = _import_offenders()
    assert not offenders, (
        "psycopg is a benchmark comparison target only; the framework and the "
        "services use the native driver and hyperdjango.db's own DB-API "
        "module:\n\n" + "\n".join(offenders)
    )


def test_no_psycopg_name_in_framework_or_services():
    offenders = _name_offenders()
    assert not offenders, (
        "psycopg is named in framework or service source. State the behaviour "
        "as the platform's own (the PEP 249 / SQL-standard mapping, the native "
        "driver's contract), never by reference to another driver:\n\n"
        + "\n".join(offenders)
    )


def test_psycopg_only_in_the_comparison_group():
    offenders = _pyproject_offenders()
    assert not offenders, (
        f"psycopg may be listed only in the [{COMPARISON_GROUP}] dependency "
        "group, so the dev environment runs every suite without it:\n\n"
        + "\n".join(offenders)
    )


def test_the_comparison_group_still_has_it():
    """The comparative benchmarks still have their comparison target."""
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text())
    group = data["dependency-groups"][COMPARISON_GROUP]
    assert any(_requirement_name(r) == "psycopg" for r in group), group


def test_allowlist_only_shrinks():
    """An allowlisted file that no longer names psycopg is removed from the list."""
    stale = [
        rel
        for rel in _ALLOWED
        if not (REPO_ROOT / rel).exists()
        or not _NAME.search(read_source(REPO_ROOT / rel) or "")
    ]
    assert not stale, f"no longer name psycopg — drop them from _ALLOWED: {stale}"


def test_the_gate_reads_the_trees():
    files = _files()
    assert sum(1 for f in files if f.suffix == ".py") > 300, len(files)
    assert any(f.is_relative_to(REPO_ROOT / "services") for f in files)
