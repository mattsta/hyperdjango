"""Gate: a string is read as a bool by ``conf.parse_bool``, never by a private set.

``conf.parse_bool`` refuses an unknown spelling because reading every
unrecognised string as False "turned a typo ... into a value nobody sent".
Copies still did exactly that: the job admin read ``?enabled=flase`` as False,
the marketplace read ``series=yes`` as False, HyperSecret read
``?purge=true`` as no purge (only ``1`` counted), OAuth2 kept its own truthy
set. Each now reads through ``parse_bool`` (or a typed ``bool`` field of a
``QueryParams`` model, which does).

Refused in ``hyperdjango/`` and ``services/``:

* a membership test against a literal truthy set -- a tuple/list/set holding
  ``"true"`` and another truthy spelling (``"1"``, ``"yes"``, ``"on"``) --
  outside ``hyperdjango/conf.py`` (the owner) and ``hyperdjango/table_storage.py``
  (PostgreSQL's own reloption spellings, ``t``/``y``, are a catalog grammar);
* comparing a request or query parameter (``request.query(..)``,
  ``request.GET.get(..)``, ``params.get(..)``) to ``"1"``/``"true"``/``"yes"``/
  ``"on"`` -- one spelling of yes, every other spelling silently no;
* comparing an environment variable (``os.environ.get(..)``, ``os.getenv(..)``,
  ``os.environ[..]``) to one of those spellings -- a runner or tool switch is
  read by ``conf.env_flag``, which reads it with ``parse_bool`` and refuses a
  spelling that is not a boolean naming the variable (the test runner's
  ``HYPER_TEST_*`` switches read ``== "1"``, so ``true`` meant off).

A grammar's own keywords (a rule DSL's ``true``/``false``) and a protocol's
fixed header value (``HX-Request: true``) are not lenient readers and are not
matched.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
_ALLOWED = frozenset({"hyperdjango/conf.py", "hyperdjango/table_storage.py"})

_TRUTHY = frozenset({"1", "yes", "on", "t", "y"})
_YES = frozenset({"1", "true", "yes", "on"})
_PARAM_RECEIVERS = frozenset({"request", "params", "GET", "query_params", "query"})


def _strings(node: ast.AST) -> set[str]:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return {
            e.value.lower()
            for e in node.elts
            if isinstance(e, ast.Constant) and isinstance(e.value, str)
        }
    return set()


def _is_param_read(node: ast.AST) -> bool:
    """``request.query(..)`` / ``request.GET.get(..)`` / ``params.get(..)``."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    if node.func.attr not in ("query", "get"):
        return False
    receiver = node.func.value
    name = (
        receiver.id
        if isinstance(receiver, ast.Name)
        else receiver.attr
        if isinstance(receiver, ast.Attribute)
        else ""
    )
    return name in _PARAM_RECEIVERS


def _is_env_read(node: ast.AST) -> bool:
    """``os.environ.get(..)`` / ``os.getenv(..)`` / ``os.environ[..]``."""
    if isinstance(node, ast.Subscript):
        target = node.value
        return isinstance(target, ast.Attribute) and target.attr == "environ"
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
        return False
    func = node.func
    if func.attr == "getenv":
        return True
    return (
        func.attr == "get"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "environ"
    )


def violations_in(source: str, label: str) -> list[str]:
    if label in _ALLOWED:
        return []
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Compare):
            continue
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.In, ast.NotIn)):
                spelled = _strings(right)
                if "true" in spelled and spelled & _TRUTHY:
                    found.append(
                        f"{label}:{node.lineno}: a private truthy set {sorted(spelled)}"
                    )
            elif (
                isinstance(op, (ast.Eq, ast.NotEq))
                and isinstance(right, ast.Constant)
                and isinstance(right.value, str)
                and right.value.lower() in _YES
                and _is_param_read(node.left)
            ):
                found.append(
                    f"{label}:{node.lineno}: a request parameter compared to "
                    f"{right.value!r}"
                )
            elif (
                isinstance(op, (ast.Eq, ast.NotEq))
                and isinstance(right, ast.Constant)
                and isinstance(right.value, str)
                and right.value.lower() in _YES
                and _is_env_read(node.left)
            ):
                found.append(
                    f"{label}:{node.lineno}: an environment switch compared to "
                    f"{right.value!r} (conf.env_flag)"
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


def test_the_gate_refuses_a_lenient_bool() -> None:
    assert violations_in('x = q.lower() in ("true", "1", "yes")\n', "a.py")
    assert violations_in('x = p.get("series", "") in ("1", "true")\n', "b.py")
    assert violations_in('x = request.query("purge") == "1"\n', "c.py")
    assert violations_in('x = request.GET.get("all") == "true"\n', "d.py")
    assert not violations_in('x = v in ("true", "false")\n', "e.py"), "a grammar"
    assert not violations_in(
        'x = request.headers.get("hx-request") == "true"\n', "f.py"
    ), "a protocol header"
    assert not violations_in('x = s in ("true", "on", "t")\n', "hyperdjango/conf.py")
    assert violations_in('x = os.environ.get("HYPER_TEST_X") == "1"\n', "g.py")
    assert violations_in('x = os.getenv("HYPER_TEST_X") == "true"\n', "h.py")
    assert violations_in('x = os.environ["HYPER_TEST_X"] == "1"\n', "i.py")
    assert not violations_in('x = os.environ.get("MODE") == "fast"\n', "j.py")


def test_bools_are_read_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} lenient string->bool reader(s). Read a bool with "
        "hyperdjango.conf.parse_bool (or a bool field of a QueryParams model), "
        "which refuses an unknown spelling by name:\n" + "\n".join(found)
    )
