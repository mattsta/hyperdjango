"""Validation gate: the bundled services' people are platform accounts.

Nine bundled services once kept a user table of their own — hypernews's
``hn_users`` and eight more — with a password column, a login, a session and
groups of their own beside the platform's ``hyper_users``. Their ids collided
with platform ids by construction, and a session rebuilt by id picked up the
RBAC groups of the platform account that shared the number (a superuser's,
when it was the admin's). The framework grew a per-table session source to
contain that, and then every service moved onto the platform user with a
profile keyed by it; the per-table source is gone from the framework. This
gate keeps a parallel account authority from coming back in ``services/``.

Three rules, over every module git counts under ``services/``, with NO
allowlist:

1. **No account model.** An ORM model (a class that subclasses ``Model`` or a
   model already found in the same file, or declares a ``Meta.table``) is an
   ACCOUNT when it declares a password column — a field named ``password``,
   ``hashed_password`` or ending in ``password_hash`` — or names a table
   ending in ``_users``. A service's people are ``hyper_users`` rows; what it
   knows about them is a ``ProfileMixin`` profile keyed by the account.
2. **No per-table session source.** The names that declared one —
   ``SessionPrincipal``, ``PLATFORM_PRINCIPAL``, ``no_groups`` — may not be
   imported or referenced.
3. **No session source argument.** ``SessionAuth(...)`` and
   ``build_session_data(...)`` take no ``principal=``: a session names a
   platform account and nothing else.

Request bodies (``BaseModel`` subclasses with a ``password: str`` field) are
not ORM models and are not accounts.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: The names the removed per-table session source was declared with.
REMOVED_PRINCIPAL_NAMES = frozenset(
    {"SessionPrincipal", "PLATFORM_PRINCIPAL", "no_groups"}
)
#: Calls that would name a session's account source.
_SOURCE_TAKING_CALLS = frozenset({"SessionAuth", "build_session_data"})


@dataclass(frozen=True, slots=True)
class Offence:
    """One place a service stands up an account authority of its own."""

    path: str
    line: int
    rule: str
    detail: str


def _terminal_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Call):
        return _terminal_name(node.func)
    return ""


def _is_password_column(name: str) -> bool:
    return (
        name == "password"
        or name == "hashed_password"
        or name.endswith("password_hash")
    )


def _meta_table(cls: ast.ClassDef) -> str:
    for item in cls.body:
        if isinstance(item, ast.ClassDef) and item.name == "Meta":
            for stmt in item.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and any(
                        isinstance(t, ast.Name) and t.id == "table"
                        for t in stmt.targets
                    )
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    return stmt.value.value
    return ""


def _account_offences(tree: ast.Module, path: str) -> list[Offence]:
    models: set[str] = set()
    found: list[Offence] = []
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    # A model may subclass another model of the same file defined earlier or
    # later; iterate until the set is stable.
    changed = True
    while changed:
        changed = False
        for cls in classes:
            if cls.name in models:
                continue
            bases = {_terminal_name(base) for base in cls.bases}
            if "Model" in bases or bases & models or _meta_table(cls):
                models.add(cls.name)
                changed = True
    for cls in classes:
        if cls.name not in models:
            continue
        table = _meta_table(cls)
        if table.endswith("_users"):
            found.append(
                Offence(
                    path, cls.lineno, "account model", f"{cls.name}: table {table!r}"
                )
            )
        for stmt in cls.body:
            if (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and _is_password_column(stmt.target.id)
            ):
                found.append(
                    Offence(
                        path,
                        stmt.lineno,
                        "account model",
                        f"{cls.name}.{stmt.target.id} is a password column",
                    )
                )
    return found


def _principal_offences(tree: ast.Module, path: str) -> list[Offence]:
    found: list[Offence] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in REMOVED_PRINCIPAL_NAMES:
                    found.append(
                        Offence(
                            path, node.lineno, "session source", f"imports {alias.name}"
                        )
                    )
        elif isinstance(node, ast.Name) and node.id in REMOVED_PRINCIPAL_NAMES:
            found.append(Offence(path, node.lineno, "session source", node.id))
        elif isinstance(node, ast.Attribute) and node.attr in REMOVED_PRINCIPAL_NAMES:
            found.append(Offence(path, node.lineno, "session source", node.attr))
        elif isinstance(node, ast.Call):
            name = _terminal_name(node.func)
            if name in _SOURCE_TAKING_CALLS and any(
                kw.arg == "principal" for kw in node.keywords
            ):
                found.append(
                    Offence(
                        path, node.lineno, "session source", f"{name}(principal=...)"
                    )
                )
    return found


def offences(source: str, path: str) -> list[Offence]:
    """Every account authority ``source`` stands up beside the platform's."""
    tree = ast.parse(source, filename=path)
    return _account_offences(tree, path) + _principal_offences(tree, path)


def _scan() -> list[Offence]:
    found: list[Offence] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        source = read_source(path)
        if source is None:
            continue
        found.extend(offences(source, path.relative_to(REPO_ROOT).as_posix()))
    return found


def test_the_detector_sees_every_shape():
    source = """
from hyperdjango.auth import SessionPrincipal, SessionAuth, build_session_data
from hyperdjango.models import Model, Field
from hyperdjango.validation import BaseModel

class Base(TimestampMixin, Model):
    pass

class AppUser(Base):
    password_hash: str = Field(default="")

class Legacy:
    class Meta:
        table = "app_users"
    name: str = ""

class LoginBody(BaseModel):
    password: str = ""

auth = SessionAuth(secret="s", principal=SessionPrincipal("x", AppUser))
session = build_session_data(1, None, principal=auth.principal)
"""
    found = offences(source, "services/example/app.py")
    shapes = sorted((o.rule, o.detail) for o in found)
    assert ("account model", "AppUser.password_hash is a password column") in shapes
    assert ("account model", "Legacy: table 'app_users'") in shapes
    assert ("session source", "imports SessionPrincipal") in shapes
    assert ("session source", "SessionAuth(principal=...)") in shapes
    assert ("session source", "build_session_data(principal=...)") in shapes
    assert not any("LoginBody" in detail for _, detail in shapes), shapes


def test_services_use_the_platform_user():
    found = _scan()
    assert not found, (
        "a bundled service stands up an account authority beside hyper_users — "
        "its people are platform accounts (hyperdjango.auth.signin signs them "
        "in) and what it knows about them is a ProfileMixin profile keyed by "
        "the account:\n"
        + "\n".join(f"  {o.path}:{o.line} [{o.rule}] {o.detail}" for o in found)
    )
