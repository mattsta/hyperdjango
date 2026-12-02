"""One views tree, two fronts, one route table.

``hyperdjango.routing`` had two file-based routers that each walked the tree
with a grammar of its own: ``users/[id].py`` was ``<int:id>`` named
``users-detail`` for Django and an untyped ``{id}`` named ``users_id`` for a
HyperApp; ``view`` answered every method on one and GET and POST on the
other; a third copy of the parameter types (``routing/conventions.py``) had no
importer. Both fronts now read :func:`hyperdjango.routing.scan.scan_views`.
This holds them to it: the same tree gives the same paths, names and
parameter types on both, ``view`` serves every method on both, and the
scanner is the only module that walks a views tree.
"""

import ast
import re
import sys
from pathlib import Path

import pytest

from hyperdjango.routing.discovery import discover_file_routes
from hyperdjango.routing.file_router import discover_routes
from hyperdjango.routing.scan import HTTP_METHODS

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

TREE: dict[str, str] = {
    "index.py": "def view(request):\n    return 'home'\n",
    "about.py": "def get(request):\n    return 'about'\n",
    "users/index.py": "def get(request):\n    return 'users'\n",
    "users/[id].py": (
        "def get(request, id):\n    return 'one'\n"
        "def delete(request, id):\n    return 'gone'\n"
    ),
    "blog/[slug].py": "def view(request, slug):\n    return slug\n",
    "accounts/[username]/index.py": "def get(request, username):\n    return 'me'\n",
    "api/health.py": "def get(request):\n    return 'ok'\n",
    "_private.py": "def get(request):\n    return 'hidden'\n",
}

_DJANGO_PARAM = re.compile(r"<(\w+):(\w+)>\Z")
_HYPER_PARAM = re.compile(r"\{(\w+):(\w+)\}\Z")


def _write(root: Path) -> None:
    for rel, source in TREE.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source)


def _from_django(route: str) -> tuple[tuple[str, str], ...]:
    parts = [p for p in route.split("/") if p]
    out: list[tuple[str, str]] = []
    for part in parts:
        match = _DJANGO_PARAM.match(part)
        out.append(("", part) if match is None else (match[2], match[1]))
    return tuple(out)


def _from_hyper(pattern: str) -> tuple[tuple[str, str], ...]:
    parts = [p for p in pattern.split("/") if p]
    out: list[tuple[str, str]] = []
    for part in parts:
        match = _HYPER_PARAM.match(part)
        out.append(("", part) if match is None else (match[1], match[2]))
    return tuple(out)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    _write(tmp_path)
    return tmp_path


def test_both_fronts_read_one_route_table(tree: Path) -> None:
    django = {p.name: _from_django(str(p.pattern)) for p in discover_file_routes(tree)}
    hyper = {
        name: _from_hyper(pattern) for _m, pattern, _h, name in discover_routes(tree)
    }
    assert django == hyper
    assert django["users-id"] == (("", "users"), ("id", "int"))
    assert django["blog-slug"] == (("", "blog"), ("slug", "slug"))
    assert django["accounts-username"] == (("", "accounts"), ("username", "str"))
    assert django["index"] == ()
    assert "private" not in django


def test_view_serves_every_method_on_both(tree: Path) -> None:
    hyper = discover_routes(tree)
    assert sorted(m for m, _p, _h, name in hyper if name == "blog-slug") == sorted(
        HTTP_METHODS
    )
    assert sorted(m for m, _p, _h, name in hyper if name == "users-id") == [
        "DELETE",
        "GET",
    ]


def test_static_routes_come_before_parameterised_ones(tree: Path) -> None:
    names = [p.name for p in discover_file_routes(tree)]
    first_param = next(
        i
        for i, n in enumerate(names)
        if n in {"users-id", "blog-slug", "accounts-username"}
    )
    assert all(
        n not in {"users-id", "blog-slug", "accounts-username"}
        for n in names[:first_param]
    )
    assert set(names[first_param:]) == {"users-id", "blog-slug", "accounts-username"}


def test_a_missing_tree_has_no_routes(tmp_path: Path) -> None:
    assert discover_routes(tmp_path / "absent") == []
    assert discover_file_routes(tmp_path / "absent") == []


def test_only_the_scanner_walks_a_views_tree() -> None:
    """No other routing module imports by file location or keeps a
    parameter-type table: the scanner is the one owner."""
    offenders: list[str] = []
    for path in shipped(REPO_ROOT / "hyperdjango" / "routing", "*.py"):
        if path.name == "scan.py":
            continue
        source = read_source(path)
        if source is None:
            continue
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {
                "spec_from_file_location",
                "iterdir",
            }:
                offenders.append(f"{path.name}:{node.lineno} {node.attr}")
            if isinstance(node, ast.Constant) and node.value == "slug":
                offenders.append(f"{path.name}:{node.lineno} a parameter-type table")
    assert not offenders, offenders
    assert not (REPO_ROOT / "hyperdjango" / "routing" / "conventions.py").exists()
