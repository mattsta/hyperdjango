"""Validation gate: a digit check on text is an ASCII digit check.

What was wrong. ``str.isdigit()`` is True for every Unicode digit, not only
``0-9``: ``"²".isdigit()`` is True and ``int("²")`` raises, so a reader that
gated ``int(raw)`` on ``raw.isdigit()`` answered ``?limit=²`` with a 500
(marketplace's analytics ``page_limit`` and public ``_public_limit``). The
looser ``isdecimal`` admits ``"٣"``, which ``int()`` reads as 3 — two
spellings, one number, so a check meant to make a parse injective does not.
The platform's parsers (``limits.bounded_int``, the claim parsers in
``orgs``/``tenancy``) pair the check with ``isascii()``; hand parsers kept by
copy did not.

What this holds, over every tracked module under ``hyperdjango/`` and
``services/``: a call to ``.isdigit()``, ``.isdecimal()`` or ``.isnumeric()``
on a receiver appears in a function (or module body) that also calls
``.isascii()`` on the same receiver, as written. A check that is a policy
question about characters rather than a guard on a parse may be listed in
``_NOT_A_PARSE`` with its reason.
"""

import ast
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_TREES = ("hyperdjango", "services")
_DIGIT_CHECKS = frozenset({"isdigit", "isdecimal", "isnumeric"})

#: (path, function, receiver) → why that check guards no parse.
_NOT_A_PARSE: frozendict[tuple[str, str, str], str] = frozendict(
    {
        ("hyperdjango/auth/validators.py", "validate", "password"): (
            "the entirely-numeric password rule: a password of any Unicode "
            "digits is as guessable as one of ASCII digits, and nothing parses it"
        ),
    }
)


def _scopes(tree: ast.Module) -> list[tuple[str, ast.AST]]:
    """The module body and every function, each judged on its own."""
    found: list[tuple[str, ast.AST]] = [("<module>", tree)]
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            found.append((node.name, node))
    return found


def _own_calls(scope: ast.AST) -> list[ast.Call]:
    """Calls in ``scope`` that are not inside a nested function."""
    calls: list[ast.Call] = []
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            if scope is not node:
                continue
        if isinstance(node, ast.Call):
            calls.append(node)
        stack.extend(ast.iter_child_nodes(node))
    return calls


def findings(tree: ast.Module) -> list[tuple[int, str, str, str]]:
    """(line, function, receiver, method) for each digit check with no
    ``isascii()`` of the same receiver beside it."""
    found: list[tuple[int, str, str, str]] = []
    for name, scope in _scopes(tree):
        calls = _own_calls(scope)
        ascii_receivers = {
            ast.unparse(call.func.value)
            for call in calls
            if isinstance(call.func, ast.Attribute) and call.func.attr == "isascii"
        }
        for call in calls:
            func = call.func
            if not isinstance(func, ast.Attribute) or func.attr not in _DIGIT_CHECKS:
                continue
            receiver = ast.unparse(func.value)
            if receiver not in ascii_receivers:
                found.append((call.lineno, name, receiver, func.attr))
    return found


def test_every_digit_check_is_ascii() -> None:
    tracked = repo_files(_ROOT)
    offenders: list[str] = []
    for tree_name in _TREES:
        for path in sorted(shipped((_ROOT / tree_name), "*.py")):
            if exempt(path, "test_digit_checks_are_ascii"):
                continue
            if path not in tracked:
                continue
            source = read_source(path)
            if source is None:
                continue
            rel = path.relative_to(_ROOT).as_posix()
            for line, function, receiver, method in findings(
                ast.parse(source, filename=str(path))
            ):
                if (rel, function, receiver) in _NOT_A_PARSE:
                    continue
                offenders.append(
                    f"{rel}:{line}: {function}(): {receiver}.{method}() "
                    f"without {receiver}.isascii()"
                )
    assert not offenders, (
        '"²".isdigit() is True and int("²") raises; pair the check with '
        ".isascii(), or parse with limits.bounded_int:\n" + "\n".join(offenders)
    )


def test_the_detector_sees_each_shape() -> None:
    source = (
        "def bare(raw):\n"
        "    return raw.isdigit() and int(raw)\n"
        "def paired(raw):\n"
        "    return raw.isascii() and raw.isdigit()\n"
        "def other_receiver(raw, text):\n"
        "    return text.isascii() and raw.isdecimal()\n"
        "def nested(raw):\n"
        "    raw.isascii()\n"
        "    def inner():\n"
        "        return raw.isnumeric()\n"
        "    return inner\n"
        "value = CLAIM.isdigit()\n"
    )
    assert sorted((fn, recv, m) for _, fn, recv, m in findings(ast.parse(source))) == [
        ("<module>", "CLAIM", "isdigit"),
        ("bare", "raw", "isdigit"),
        ("inner", "raw", "isnumeric"),
        ("other_receiver", "raw", "isdecimal"),
    ]
