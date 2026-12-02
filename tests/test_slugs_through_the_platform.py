"""Gate: slugs are made by ``hyperdjango.slugs.slugify``.

There were three slug rules in Python and a fourth in the admin's JavaScript:
``fields.slugify`` deleted non-ASCII letters (``аcme`` became ``cme``),
``orgs.normalize_slug`` refused them, HyperNews decomposed accents first, and
the prepopulate script decomposed, kept ``_`` and cut at 200 characters where
the server cut at 50. ``hyperdjango.slugs`` is now the rule, and the admin
script asks the server for each slug.

Refused outside ``hyperdjango/slugs.py`` in ``hyperdjango/`` and
``services/``:

* a function named ``slugify`` (``title_slug``-style adapters that call the
  platform are fine);
* a string holding the slug separator class ``[^a-z0-9]`` (any case variant);
* a Unicode decomposition (``normalize("NFKD"``/``'NFKD'``) -- the
  transliteration step, in Python or in an emitted script.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_OWNER = "hyperdjango/slugs.py"

_SEPARATOR_CLASS = re.compile(r"\[\^a-z(A-Z)?0-9\]")
_NFKD = re.compile(r"""normalize\(\s*['"]NFKD['"]""")


def violations_in(source: str, label: str) -> list[str]:
    if label == _OWNER:
        return []
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "slugify"
        ):
            found.append(f"{label}:{node.lineno}: def slugify")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "normalize"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "NFKD"
        ):
            found.append(f"{label}:{node.lineno}: an NFKD transliteration")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            if _SEPARATOR_CLASS.search(node.value):
                found.append(f"{label}:{node.lineno}: a slug separator class")
            if _NFKD.search(node.value):
                found.append(f"{label}:{node.lineno}: an NFKD step in emitted code")
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, relative)
    return out


def test_the_gate_refuses_a_second_slug_rule() -> None:
    assert violations_in("def slugify(t):\n    return t\n", "a.py")
    assert violations_in('import re\nR = re.compile(r"[^a-z0-9]+")\n', "b.py")
    assert violations_in(
        "import unicodedata\nx = unicodedata.normalize('NFKD', 'é')\n", "c.py"
    )
    assert violations_in("JS = \"s.normalize('NFKD')\"\n", "d.py")
    assert not violations_in("def title_slug(t):\n    return t\n", "e.py")
    assert not violations_in('R = r"[^a-z0-9]+"\n', _OWNER)


def test_slugs_go_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} second slug rule(s). Make a slug with "
        "hyperdjango.slugs.slugify (transliterate= / truncate= say how):\n"
        + "\n".join(found)
    )
