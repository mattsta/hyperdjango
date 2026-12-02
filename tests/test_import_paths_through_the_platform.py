"""Gate: a ``module:attribute`` import path is read by ``hyperdjango.appload``.

``hyper setup --seed`` split its own ``module:func`` beside
``appload.load_app`` (a different default, a raw traceback for a path naming
nothing), and the services registry split ``app_path`` by hand.
``appload.split_import_path`` is now the one reader; ``load_app`` and
``load_callable`` load through it.

Refused in ``hyperdjango/`` and ``services/`` outside
``hyperdjango/appload.py``: ``.partition(":")`` / ``.split(":", ...)`` /
``.rpartition(":")`` of a value named as an import path (``app_path``,
``import_path``, ``seed``, ``seed_path``, ``app``, ``args.app``,
``args.seed``).

Two more dotted-path loaders sat beside it -- ``AUTH_PASSWORD_VALIDATORS``'
``_import_class`` and the validation engine's ``ImportString`` -- each
splitting at the last dot, importing, and reading the attribute itself, with
its own rules for a module and a missing name. Both load through
``appload.load_object`` now, and a function that imports a module by name
and then reads an attribute named at runtime off it (``getattr(m, name)``,
``m.__dict__[name]``) is refused too.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_OWNER = "hyperdjango/appload.py"
_IMPORT_PATH_NAMES = frozenset({"app_path", "import_path", "seed", "seed_path", "app"})


def _names_an_import_path(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in _IMPORT_PATH_NAMES
    if isinstance(node, ast.Attribute):
        return node.attr in _IMPORT_PATH_NAMES
    return False


def _calls_import_module(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and (
        (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module")
        or (isinstance(node.func, ast.Name) and node.func.id == "import_module")
    )


def _reads_a_named_attribute(node: ast.AST) -> bool:
    """``getattr(x, name)`` with a runtime name, or ``x.__dict__[name]``."""
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "getattr"
        and len(node.args) >= 2
        and not isinstance(node.args[1], ast.Constant)
    ):
        return True
    return (
        isinstance(node, ast.Subscript)
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "__dict__"
    )


def _dotted_loaders(tree: ast.AST, label: str) -> list[str]:
    """A function that imports a module by name and then reads an attribute
    named at runtime off it: a second dotted-path loader."""
    found: list[str] = []
    for scope in ast.walk(tree):
        if not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = list(ast.walk(scope))
        if any(_calls_import_module(n) for n in body) and any(
            _reads_a_named_attribute(n) for n in body
        ):
            found.append(
                f"{label}:{scope.lineno}: {scope.name} loads a dotted path by hand "
                "(import_module + a runtime attribute read)"
            )
    return found


def violations_in(source: str, label: str) -> list[str]:
    if label == _OWNER:
        return []
    tree = ast.parse(source, filename=label)
    found: list[str] = _dotted_loaders(tree, label)
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in ("partition", "rpartition", "split", "rsplit")
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == ":"
            and _names_an_import_path(node.func.value)
        ):
            found.append(
                f"{label}:{node.lineno}: an import path split by hand "
                f"({ast.unparse(node)})"
            )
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


def test_the_gate_refuses_a_hand_split_import_path() -> None:
    assert violations_in('m, f = args.seed.split(":", 1)\n', "a.py")
    assert violations_in('m = self.app_path.split(":", 1)[0]\n', "b.py")
    assert violations_in('m = import_path.partition(":")[0]\n', "c.py")
    assert not violations_in('h, p = host.rsplit(":", 1)\n', "d.py"), "not a path"
    assert not violations_in('m, _, a = import_path.partition(":")\n', _OWNER)


def test_the_gate_refuses_a_second_dotted_path_loader() -> None:
    by_getattr = (
        "import importlib\n"
        "def load(path):\n"
        "    module, _, name = path.rpartition('.')\n"
        "    return getattr(importlib.import_module(module), name)\n"
    )
    assert violations_in(by_getattr, "a.py"), "import_module + getattr(name)"
    by_dict = (
        "import importlib\n"
        "def load(path):\n"
        "    m = importlib.import_module(path)\n"
        "    return m.__dict__['Cls']\n"
    )
    assert violations_in(by_dict, "b.py"), "import_module + __dict__[...]"
    side_effect = (
        "import importlib\ndef register(name):\n    importlib.import_module(name)\n"
    )
    assert not violations_in(side_effect, "c.py"), "importing for registration"
    assert not violations_in(by_getattr, _OWNER)


def test_import_paths_are_read_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} import path(s) split by hand. Read module:attribute "
        "with hyperdjango.appload.split_import_path, load with load_app / "
        "load_callable:\n" + "\n".join(found)
    )
