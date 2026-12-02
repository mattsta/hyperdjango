"""Validation gate: a password somebody chose is hashed only through the verb that validates it.

``hash_password`` turns any string into a stored argon2 hash; it judges
nothing. The password policy — minimum length, the common-password list,
all-numeric, similarity to the account's own names — runs in
``hash_chosen_password`` (``hyperdjango.auth.validators``), which
``User.set_password``, ``PermissionChecker.create_user``, the password-reset
confirmation and the admin's password form all go through. Seven registration
and password-change handlers across the bundled services called
``hash_password`` on the submitted password directly, so "password123" or a
password that is the username became a real account's password on each of
them while every framework path refused it.

The rule this gate holds, over every module git counts under ``hyperdjango/``
and ``services/``: a call to ``hash_password`` (in any import spelling, native
or ``hyperdjango.auth``) is one of

1. a hash of ``seed_password(...)`` — a seed's generated or operator-configured
   credential, never a request's;
2. a hash of a string literal — a fixed platform value such as the dummy hash
   that equalises login timing;
3. a call inside one of the ALLOWED functions below, each with the reason its
   password is not a newly chosen one or is already judged by the policy.

Anything else — a hash of a variable, a form field, a JSON value — is a chosen
password skipping the validators, and is refused by file and line. The fix is
``hash_chosen_password(password, PasswordSubject(...))`` (or
``user.set_password(password)`` on a ``hyperdjango.auth.user.User``); its
``PasswordValidationError`` answers as the unified 400 with
``errors.password``, or is caught to re-render the form.

The allowlist may only shrink: an entry that no longer names a function
calling ``hash_password`` fails the gate.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCAN_DIRS = ("hyperdjango", "services")

# Modules whose ``hash_password`` is the bare hasher.
_HASHER_MODULES = frozenset(
    {
        "hyperdjango.auth",
        "hyperdjango.auth.passwords",
        "hyperdjango.native",
        "hyperdjango.native._crypto",
    }
)

# (repo-relative path, enclosing function qualname) -> why its hash_password
# call is not an unjudged chosen password.
ALLOWED: dict[tuple[str, str], str] = {
    ("hyperdjango/auth/passwords.py", "hash_password"): (
        "the hasher itself: the configured-algorithm dispatch over the native "
        "argon2id primitive"
    ),
    ("hyperdjango/auth/validators.py", "hash_chosen_password"): (
        "the verb: it runs validate_password_or_raise on the password before hashing it"
    ),
    ("hyperdjango/auth/permissions.py", "PermissionChecker.verify_credentials"): (
        "transparent rehash of the password this login just verified against "
        "the stored hash — not a new password, and refusing it would lock out "
        "an account whose password predates a policy change"
    ),
    ("hyperdjango/cli.py", "cmd_createsuperuser._create"): (
        "the operator at a terminal: the interactive prompt runs "
        "validate_password and offers an explicit bypass, the unattended path "
        "refuses a password the validators reject — both before this hash"
    ),
}


@dataclass(frozen=True, slots=True)
class HashCall:
    """One ``hash_password`` call site."""

    path: str
    line: int
    function: str
    permitted_by_shape: bool


def _hasher_names(tree: ast.Module) -> frozenset[str]:
    """The local names the module binds to a bare ``hash_password``."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module in _HASHER_MODULES:
            for alias in node.names:
                if alias.name == "hash_password":
                    names.add(alias.asname or alias.name)
    return frozenset(names)


def _is_hasher_call(node: ast.Call, names: frozenset[str]) -> bool:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in names
    # ``passwords.hash_password(...)`` / ``_crypto.hash_password(...)``.
    return isinstance(func, ast.Attribute) and func.attr == "hash_password"


def _permitted_by_shape(node: ast.Call) -> bool:
    """A seed credential or a literal: never a request's password."""
    if len(node.args) != 1 or node.keywords:
        return False
    arg = node.args[0]
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return True
    return (
        isinstance(arg, ast.Call)
        and isinstance(arg.func, ast.Name)
        and arg.func.id == "seed_password"
    )


class _Collector(ast.NodeVisitor):
    def __init__(self, path: str, names: frozenset[str]):
        self.path = path
        self.names = names
        self.scope: list[str] = []
        self.found: list[HashCall] = []

    def _scoped(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _scoped
    visit_AsyncFunctionDef = _scoped
    visit_ClassDef = _scoped

    def visit_Call(self, node: ast.Call):
        if _is_hasher_call(node, self.names):
            self.found.append(
                HashCall(
                    path=self.path,
                    line=node.lineno,
                    function=".".join(self.scope) or "<module>",
                    permitted_by_shape=_permitted_by_shape(node),
                )
            )
        self.generic_visit(node)


def hash_calls(source: str, path: str) -> list[HashCall]:
    """Every ``hash_password`` call in ``source``."""
    tree = ast.parse(source, filename=path)
    collector = _Collector(path, _hasher_names(tree))
    collector.visit(tree)
    return collector.found


def _scan() -> list[HashCall]:
    calls: list[HashCall] = []
    for directory in SCAN_DIRS:
        for path in sorted(shipped((REPO_ROOT / directory), "*.py")):
            source = read_source(path)
            if source is None:
                continue
            calls.extend(hash_calls(source, path.relative_to(REPO_ROOT).as_posix()))
    return calls


def _offenders(calls: list[HashCall]) -> list[HashCall]:
    return [
        c
        for c in calls
        if not c.permitted_by_shape and (c.path, c.function) not in ALLOWED
    ]


def test_no_chosen_password_is_hashed_without_the_policy():
    offenders = _offenders(_scan())
    assert not offenders, (
        "hash_password called on a password that did not pass the password "
        "policy — use hash_chosen_password(password, PasswordSubject(...)) or "
        "user.set_password(password):\n"
        + "\n".join(f"  {c.path}:{c.line} in {c.function}" for c in offenders)
    )


def test_allowlist_entries_still_call_the_hasher():
    live = {(c.path, c.function) for c in _scan()}
    stale = sorted(key for key in ALLOWED if key not in live)
    assert not stale, f"allowlist entries no longer calling hash_password: {stale}"


def test_the_detector_refuses_a_submitted_password():
    """The shape the services had is found; the permitted shapes are not."""
    source = (
        "from hyperdjango.auth import hash_password, seed_password\n"
        "from hyperdjango.native import hash_password as raw_hash\n"
        "async def register(request):\n"
        "    data = await request.json()\n"
        "    a = hash_password(data['password'])\n"
        "    b = raw_hash(form.cleaned_data['password'])\n"
        "    c = hash_password(seed_password('admin'))\n"
        "    d = hash_password('fixed-dummy')\n"
    )
    calls = hash_calls(source, "services/example/app.py")
    assert [(c.line, c.function) for c in _offenders(calls)] == [
        (5, "register"),
        (6, "register"),
    ]
    assert [c.line for c in calls if c.permitted_by_shape] == [7, 8]
