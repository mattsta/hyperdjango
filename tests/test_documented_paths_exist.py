"""Gate: every module, file and tree entry the documentation names exists.

What was wrong. Pages named the package's modules and files by hand, and the
code moved under them: a ``hyperdjango.metrics.register_health_checker`` to
register a heartbeat with (the heartbeat is published by
``hyperdjango.database.register_pool_heartbeat``), a
``hyperdjango.auth.password_validation`` module (the validators are
``hyperdjango.auth.validators``), a ``NumericPasswordValidator`` setting
value (``NumericValidator``), a ``NotificationManager`` the realtime module
no longer has. ``scripts/test_docs_name_drift.py`` resolves the dotted names
written in backticks in docs/; this holds the spellings a reader copies a
path from, on every published page.

What this holds, in every published Markdown page -- docs/ (not the
gitignored docs/internal/), the top-level pages and every page under
services/ -- prose and code alike:

* ``hyperdjango/<path>`` names a file or directory of the package (a module
  may be spelled without its ``.py``, as a box diagram wraps it);
* ``hyperdjango.<dotted>`` imports and resolves, attribute by attribute (a
  systemd unit, ``hyperdjango.target``, and a directory spelled with a
  trailing slash, ``hyperdjango.libs/``, are not modules);
* a project tree whose root line names a directory of the repository (the
  page's own service directory, or a path from the repository root) lists
  only entries that exist there.

:data:`HISTORICAL` is where a page names something deliberately gone, each
with why; it is empty.
"""

import functools
import importlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import repo_files, shipped  # noqa: E402

PACKAGE = REPO_ROOT / "hyperdjango"

#: (page, name) a page names on purpose though it no longer exists -> why.
HISTORICAL: dict[tuple[str, str], str] = {}

_PATH = re.compile(r"(?<![\w./-])hyperdjango/([\w./-]*\w)")
_DOTTED = re.compile(r"(?<![\w./-])hyperdjango((?:\.[A-Za-z_]\w*)+)(/?)")
#: A dotted spelling that ends in one of these is a file or a systemd unit
#: named like a module, not an import.
NOT_MODULE_SUFFIXES = frozenset(
    {
        "py",
        "md",
        "so",
        "toml",
        "json",
        "html",
        "log",
        "target",
        "service",
        "socket",
        "timer",
    }
)
_BRANCH = re.compile(r"[├└]── ")
_TREE_ROOT = re.compile(r"^([\w.-]+(?:/[\w.-]+)*)/\s*$")


@dataclass(frozen=True, slots=True)
class Finding:
    page: str
    line: int
    name: str
    why: str

    def render(self) -> str:
        return f"{self.page}:{self.line}: {self.name} — {self.why}"


def published_pages() -> list[Path]:
    pages = [
        *(
            p
            for p in shipped(REPO_ROOT / "docs", "*.md")
            if "internal" not in p.relative_to(REPO_ROOT).parts
        ),
        *(p for p in shipped(REPO_ROOT, "*.md") if p.parent == REPO_ROOT),
        *shipped(REPO_ROOT / "services", "*.md"),
    ]
    return sorted(set(pages))


def path_exists(rel: str) -> bool:
    """Whether ``hyperdjango/<rel>`` is a file or directory of the package, or
    ``rel`` names a module without its ``.py``."""
    target = PACKAGE / rel.rstrip("/")
    return target.exists() or target.with_name(target.name + ".py").exists()


def dotted_problem(name: str) -> str | None:
    """Why ``name`` (``hyperdjango.a.b``) does not resolve, or None."""
    parts = name.split(".")
    for size in range(len(parts), 0, -1):
        module_name = ".".join(parts[:size])
        try:
            resolved = importlib.import_module(module_name)
        except ModuleNotFoundError as exc:
            if exc.name is not None and module_name.startswith(exc.name):
                continue
            raise
        for attr in parts[size:]:
            if attr not in dir(resolved):
                return f"{'.'.join(parts[: parts.index(attr)])} has no {attr!r}"
            # dynamic-attr: the attribute is the documented name, known only as text
            resolved = getattr(resolved, attr)
        return None
    return "no such module"


@functools.cache
def _shipped_paths() -> frozenset[Path]:
    """Every file the repository ships and every directory holding one.

    A tree is judged against these, never against the checkout's disk: an
    ignored local directory (a template bytecode cache left at the root by an
    old run) is not part of the repository, and a gate that asked is_dir()
    passed on one machine and failed on another.
    """
    files = repo_files(REPO_ROOT)
    return frozenset({*files, *(parent for f in files for parent in f.parents)})


def tree_findings(rel: str, page: Path, lines: list[str]) -> list[Finding]:
    """Entries of a project tree, rooted at a directory the repository
    ships, that it does not ship."""
    findings: list[Finding] = []
    known = _shipped_paths()
    for index, line in enumerate(lines):
        root_match = _TREE_ROOT.match(line)
        if root_match is None or index + 1 >= len(lines):
            continue
        if not _BRANCH.search(lines[index + 1]):
            continue
        root_name = root_match.group(1)
        bases = [page.parent / root_name, REPO_ROOT / root_name]
        if page.parent.name == root_name:
            bases.insert(0, page.parent)
        base = next((b for b in bases if b.resolve() in known), None)
        if base is None:
            continue
        stack: list[str] = []
        for offset, entry_line in enumerate(lines[index + 1 :], start=index + 2):
            branch = _BRANCH.search(entry_line)
            if branch is None:
                break
            depth = branch.start() // 4
            entry = entry_line[branch.end() :].split()[0]
            del stack[depth:]
            stack.append(entry.rstrip("/"))
            if (base / "/".join(stack)).resolve() not in known:
                findings.append(
                    Finding(
                        rel,
                        offset,
                        "/".join(stack),
                        f"not in {base.relative_to(REPO_ROOT)}/",
                    )
                )
    return findings


def page_findings(page: Path) -> list[Finding]:
    rel = str(page.relative_to(REPO_ROOT))
    lines = page.read_text(encoding="utf-8").splitlines()
    findings = tree_findings(rel, page, lines)
    for line_no, line in enumerate(lines, start=1):
        for match in _PATH.finditer(line):
            path = match.group(1).rstrip(".")
            if not path_exists(path):
                findings.append(
                    Finding(rel, line_no, f"hyperdjango/{path}", "no such file")
                )
        for match in _DOTTED.finditer(line):
            name = "hyperdjango" + match.group(1)
            if match.group(2) or name.rsplit(".", 1)[-1] in NOT_MODULE_SUFFIXES:
                continue
            problem = dotted_problem(name)
            if problem is not None:
                findings.append(Finding(rel, line_no, name, problem))
    return [f for f in findings if (f.page, f.name) not in HISTORICAL]


def test_every_documented_path_exists() -> None:
    findings = [f for page in published_pages() for f in page_findings(page)]
    assert not findings, "documented names that do not exist:\n" + "\n".join(
        f.render() for f in findings
    )


def test_a_missing_name_is_found() -> None:
    assert not path_exists("notifications_email.py")
    assert path_exists("query_cache")
    assert dotted_problem("hyperdjango.metrics.register_health_checker") is not None
    assert dotted_problem("hyperdjango.realtime.NotificationManager") is not None
    assert dotted_problem("hyperdjango.database.register_pool_heartbeat") is None
