"""Gate: ``functools.partial`` appears nowhere in our code.

Not constructed, not imported, not named — not even to recognise one. Every
tree we write is scanned: ``hyperdjango/``, ``services/``, ``scripts/``,
``tests/`` and ``benchmarks/``. On the free-threaded build a partial shared
between threads serialises its callers (``docs/performance-ramp.md`` rule 18),
and nothing we do needs one. The replacements:

* a callable built once and called from every thread is a pinned closure
  (``immortal.bind`` / ``immortal.pin_closure``);
* a one-shot callback (``on_commit``, ``defer_effect``, ``on_rollback``, a
  thread target) is a closure — a ``lambda`` over values nothing rebinds
  before it runs, or a small module-level factory when it is built in a loop;
* a callable built per request or per statement only to carry arguments is
  no callable: a method of the object that holds them, or the arguments
  passed beside the callee.

Refused, with an EMPTY allowlist: any attribute ``partial`` of ``functools``
under any module alias (a call, an ``isinstance``, a tuple of types), the
``from functools import partial`` under any alias, and every use of the name
it binds. A function of another module that happens to be called
``partial``, or a local ``def partial``, is not ``functools.partial``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

#: Every tree we write.
_ROOTS = ("hyperdjango", "services", "scripts", "tests", "benchmarks")

#: Files allowed to reference ``functools.partial``. Empty, and meant to stay so.
_ALLOWED: frozenset[str] = frozenset()


def violations_in(source: str, label: str) -> list[str]:
    """Every reference to ``functools.partial`` in ``source``."""
    tree = ast.parse(source, filename=label)
    module_aliases: set[str] = set()
    partial_names: set[str] = set()
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "functools":
                    module_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module == "functools":
            for alias in node.names:
                if alias.name == "partial":
                    partial_names.add(alias.asname or alias.name)
                    found.append(
                        f"{label}:{node.lineno}: from functools import partial"
                    )
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr == "partial"
            and isinstance(node.value, ast.Name)
            and node.value.id in module_aliases
        ):
            found.append(f"{label}:{node.lineno}: {ast.unparse(node)}")
        elif (
            isinstance(node, ast.Name)
            and node.id in partial_names
            and isinstance(node.ctx, ast.Load)
        ):
            found.append(f"{label}:{node.lineno}: {node.id}")
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped((REPO_ROOT / root), "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            if relative in _ALLOWED:
                continue
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, relative)
    return out


def test_the_gate_refuses_every_reference() -> None:
    """The detector, on planted source: a construction, an import, an alias,
    and recognising one — each is reported; an unrelated ``partial`` is not."""
    constructed = "import functools\ncb = functools.partial(print, 1)\n"
    aliased = "import functools as ft\ncb = ft.partial(print, 1)\n"
    imported = "from functools import partial\ncb = partial(print, 1)\n"
    renamed = "from functools import partial as bind_args\ncb = bind_args(print)\n"
    recognised = (
        "import functools\n"
        "def unwrap(target):\n"
        "    while isinstance(target, functools.partial):\n"
        "        target = target.func\n"
        "    return target\n"
    )
    pinned = "import functools\nPINNED = (functools.partial,)\n"
    assert len(violations_in(constructed, "a.py")) == 1
    assert len(violations_in(aliased, "b.py")) == 1
    # The import and the use are each refused.
    assert len(violations_in(imported, "c.py")) == 2
    assert len(violations_in(renamed, "d.py")) == 2
    assert len(violations_in(recognised, "e.py")) == 1
    assert len(violations_in(pinned, "f.py")) == 1
    # A function of another module, or a local one, that is called ``partial``.
    unrelated = "import mymod\nx = mymod.partial(1)\ndef partial(v):\n    return v\n"
    assert violations_in(unrelated, "g.py") == []


def test_no_code_of_ours_references_functools_partial() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} reference(s) to functools.partial. It is forbidden in "
        "our code: use a pinned closure (immortal.bind / pin_closure) for a "
        "callable shared by every thread, a closure for a one-shot callback "
        "(a module-level factory when it is built in a loop), or a method of "
        "the object that holds the arguments on a request path "
        "(docs/performance-ramp.md rule 18):\n" + "\n".join(found)
    )
