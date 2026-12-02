"""Gate: the static URL prefix is read from STATIC_URL, in one place.

``{{ static() }}`` linked ``/static/`` (``get_static_url(name,
prefix="/static/")``) while ``StaticFilesMiddleware`` served ``STATIC_URL``,
treating its own literal default as "unset", and the application's ``static=``
fallback stripped a literal ``static/``. With ``STATIC_URL=/assets/`` every
linked asset 404ed. ``hyperdjango.staticfiles.static_url_prefix()`` is now the
one reading; the middleware, both template helpers, the Django-compat filter
and the fallback go through it.

Refused in ``hyperdjango/`` and ``services/``: a string (or f-string piece)
that spells the static prefix -- ``"/static/"``, ``"static/"``, or one that
starts with ``"/static/"`` -- outside ``hyperdjango/conf.py`` (the setting's
default). Docstrings and comments are prose, not prefixes, and are not read.

The behaviour (``STATIC_URL=/assets/`` links and serves) is proven by
``scripts/test_static_url_prefix.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")

#: Where STATIC_URL's default is declared.
_SETTING_OWNER = "hyperdjango/conf.py"

#: Modules that may spell it, and why.
_EXEMPT: dict[str, str] = {
    # Django's own STATIC_URL, read off a Django settings object that may not
    # define it; the Django runserver bridge, not the platform's setting.
    "hyperdjango/serving/management/commands/runziserver.py": "Django's STATIC_URL fallback",
}


def _docstring_nodes(tree: ast.AST) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(
            node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
        ):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _spells_prefix(text: str) -> bool:
    return text in {"/static/", "static/", "/static"} or text.startswith("/static/")


def violations_in(source: str, label: str) -> list[str]:
    """Every literal static prefix outside the setting's declaration."""
    if label == _SETTING_OWNER or label in _EXEMPT:
        return []
    tree = ast.parse(source, filename=label)
    docstrings = _docstring_nodes(tree)
    return [
        f"{label}:{node.lineno}: {node.value!r} (read static_url_prefix())"
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
        and _spells_prefix(node.value)
    ]


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, str(path.relative_to(REPO_ROOT)))
    return out


def test_the_gate_refuses_a_literal_prefix() -> None:
    """The detector, on planted source."""
    assert violations_in('def u(name, prefix="/static/"):\n    return prefix\n', "a.py")
    assert violations_in('def u(p):\n    return f"/static/{p}"\n', "b.py")
    assert violations_in('clean = path.removeprefix("static/")\n', "c.py")
    assert not violations_in('"""Served under /static/ by default."""\n', "d.py")
    assert not violations_in('X = "/static/"\n', _SETTING_OWNER)
    assert not violations_in('X = "/statics"\n', "e.py")


def test_exemptions_still_exist() -> None:
    missing = [name for name in _EXEMPT if not (REPO_ROOT / name).is_file()]
    assert not missing, f"drop the exemption for: {missing}"


def test_static_prefix_is_read_from_the_setting() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} literal static prefix(es). Link and serve static files "
        "under hyperdjango.staticfiles.static_url_prefix() / static_path_prefix() (STATIC_URL):\n"
        + "\n".join(found)
    )
