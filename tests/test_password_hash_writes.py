"""Validation gate: a stored password hash changes only through ``change_password``.

A password change is more than a new hash in a row. The account's other
sessions have to end once the new hash has committed — a stolen session is
what a person changing their password is trying to be rid of — and the
change is recorded as a ``PASSWORD_CHANGED`` security event.
``hyperdjango.auth.password_change.change_password`` does all of it; the
password-reset confirmation, the admin's password field and the bundled
services' account pages call it. hypernews's account page wrote the new hash
with a plain ``UPDATE`` and ended nothing: a session stolen before the change
stayed signed in after it.

The rule this gate holds, over every module git counts under ``hyperdjango/``
and ``services/``: nothing WRITES a ``password_hash`` column except inside one
of the ALLOWED functions below, each with its reason. A write is any of

1. an assignment to an attribute or a subscript named ``password_hash``
   (``user.password_hash = h``, ``values["password_hash"] = h``);
2. ``password_hash=`` as a keyword of a set-based ORM write
   (``.update(...)``, ``.update_or_create(...)``, ``.bulk_update(...)``);
3. a dict literal keyed ``"password_hash"`` (``transition(set={...})``, a
   ``changes`` dict handed to ``update(**changes)``);
4. ``setattr``/``store`` naming the column;
5. an SQL ``UPDATE … SET … password_hash`` in a string literal.

Constructing a row (``User(password_hash=...)``) is the account's creation,
not a change, and is not a write here; which password it may hash is the
concern of ``tests/test_password_paths_validate.py``.

The allowlist may only shrink: an entry that no longer names a function that
writes the column fails the gate.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SCAN_DIRS = ("hyperdjango", "services")
COLUMN = "password_hash"

# The set-based ORM verbs a keyword argument writes through.
_SET_BASED_WRITES = frozenset({"update", "update_or_create", "bulk_update"})
# Calls that assign an attribute named by a string.
_NAMED_ASSIGNERS = frozenset({"setattr", "store"})
_SQL_UPDATE = re.compile(
    r"\bupdate\b[^;]*?\bset\b[^;]*?\bpassword_hash\b", re.IGNORECASE | re.DOTALL
)

# (repo-relative path, enclosing function qualname) -> why this function may
# write the column.
ALLOWED: dict[tuple[str, str], str] = {
    ("hyperdjango/auth/password_change.py", "change_password"): (
        "the verb: validates, writes through QuerySet.transition, ends the "
        "account's other sessions after COMMIT and records PASSWORD_CHANGED"
    ),
    ("hyperdjango/auth/password_change.py", "set_first_password"): (
        "an account's FIRST password, written after its row was inserted with "
        "none, conditional on it still having none — the admin's add form"
    ),
    ("hyperdjango/auth/user.py", "User.set_password"): (
        "the FIRST password of an account not yet stored (it refuses a row "
        "loaded from the database): the account's creation, no session exists"
    ),
    ("hyperdjango/auth/permissions.py", "PermissionChecker.verify_credentials"): (
        "transparent rehash of the password this login just verified, "
        "conditional on the hash it verified — the same password, not a change"
    ),
    (
        "hyperdjango/admin/__init__.py",
        "HyperAdmin.register_auth_models.hash_password_hook",
    ): (
        "the admin ADD form: a new account's first password (or the unusable "
        "empty hash) goes into the row being inserted; an edit's new password "
        "is left as a ChosenPassword for change_user_row → change_password"
    ),
    ("hyperdjango/auth/sessions.py", "_seed_password_hash"): (
        "a key of the session dict being built, from which login derives the "
        "session auth hash and then drops — not the account's column"
    ),
}


@dataclass(frozen=True, slots=True)
class HashWrite:
    """One place a ``password_hash`` column is written."""

    path: str
    line: int
    function: str
    shape: str


def _is_column(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value == COLUMN


def _assigned_targets(node: ast.stmt) -> list[ast.expr]:
    if isinstance(node, ast.Assign):
        return list(node.targets)
    if isinstance(node, (ast.AugAssign, ast.AnnAssign)):
        return [node.target]
    return []


def _call_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


class _Collector(ast.NodeVisitor):
    def __init__(self, path: str):
        self.path = path
        self.scope: list[str] = []
        self.found: list[HashWrite] = []

    def _add(self, node: ast.AST, shape: str) -> None:
        self.found.append(
            HashWrite(
                path=self.path,
                line=node.lineno,
                function=".".join(self.scope) or "<module>",
                shape=shape,
            )
        )

    def _scoped(self, node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        self.scope.append(node.name)
        self.generic_visit(node)
        self.scope.pop()

    visit_FunctionDef = _scoped
    visit_AsyncFunctionDef = _scoped
    visit_ClassDef = _scoped

    def _visit_assignment(self, node: ast.stmt) -> None:
        for target in _assigned_targets(node):
            if isinstance(target, ast.Attribute) and target.attr == COLUMN:
                self._add(node, "attribute assignment")
            elif isinstance(target, ast.Subscript) and _is_column(target.slice):
                self._add(node, "subscript assignment")
        self.generic_visit(node)

    visit_Assign = _visit_assignment
    visit_AugAssign = _visit_assignment

    def visit_AnnAssign(self, node: ast.AnnAssign):
        # A class body's ``password_hash: str = Field(...)`` declares the
        # column; only an assignment through an object writes one.
        if isinstance(node.target, (ast.Attribute, ast.Subscript)):
            self._visit_assignment(node)
        else:
            self.generic_visit(node)

    def visit_Call(self, node: ast.Call):
        name = _call_name(node.func)
        if name in _SET_BASED_WRITES and any(kw.arg == COLUMN for kw in node.keywords):
            self._add(node, f"{name}({COLUMN}=...)")
        if (
            name in _NAMED_ASSIGNERS
            and len(node.args) >= 2
            and _is_column(node.args[1])
        ):
            self._add(node, f"{name}(..., {COLUMN!r}, ...)")
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict):
        if any(key is not None and _is_column(key) for key in node.keys):
            self._add(node, "dict keyed by the column")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant):
        if isinstance(node.value, str) and _SQL_UPDATE.search(node.value):
            self._add(node, "SQL UPDATE of the column")


def hash_writes(source: str, path: str) -> list[HashWrite]:
    """Every write of a ``password_hash`` column in ``source``."""
    collector = _Collector(path)
    collector.visit(ast.parse(source, filename=path))
    return collector.found


def _scan() -> list[HashWrite]:
    writes: list[HashWrite] = []
    for directory in SCAN_DIRS:
        for path in sorted(shipped((REPO_ROOT / directory), "*.py")):
            source = read_source(path)
            if source is None:
                continue
            writes.extend(hash_writes(source, path.relative_to(REPO_ROOT).as_posix()))
    return writes


def _offenders(writes: list[HashWrite]) -> list[HashWrite]:
    return [w for w in writes if (w.path, w.function) not in ALLOWED]


def test_no_password_hash_is_written_outside_the_verb():
    offenders = _offenders(_scan())
    assert not offenders, (
        "a password_hash column written outside change_password — change a "
        "stored account's password with hyperdjango.auth.change_password "
        "(a User, or a PasswordAccount naming the platform account by id), so "
        "its other sessions end once the change commits:\n"
        + "\n".join(
            f"  {w.path}:{w.line} in {w.function}: {w.shape}" for w in offenders
        )
    )


def test_allowlist_entries_still_write_the_column():
    live = {(w.path, w.function) for w in _scan()}
    stale = sorted(key for key in ALLOWED if key not in live)
    assert not stale, f"allowlist entries no longer writing {COLUMN}: {stale}"


def test_the_detector_finds_every_write_shape():
    """The shapes a change can take are found; a row's creation is not."""
    source = (
        "async def update_account(request, user, h):\n"
        "    changes = {'display_name': 'x'}\n"
        "    changes['password_hash'] = h\n"
        "    await User.objects.filter(id=user.id).update(**changes)\n"
        "    await User.objects.filter(id=user.id).update(password_hash=h)\n"
        "    user.password_hash = h\n"
        "    await qs.transition(expect={}, set={'password_hash': h})\n"
        "    setattr(user, 'password_hash', h)\n"
        "    await db.execute('UPDATE hn_users SET password_hash = $1 WHERE id = $2', h, 1)\n"
        "    User(username='new', password_hash=h)\n"
        "class Account:\n"
        "    password_hash: str = ''\n"
    )
    writes = hash_writes(source, "services/example/app.py")
    assert [w.line for w in writes] == [3, 5, 6, 7, 8, 9]
    assert {w.function for w in writes} == {"update_account"}
