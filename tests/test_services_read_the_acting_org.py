"""Validation gate: a service reads the caller's rights in the organization
the request ACTS in, never the session's active one.

What was wrong. ``request.user.org_roles``, ``.org_permissions``,
``.has_org_perm()`` and ``.in_org_role()`` answer for the session's ACTIVE
organization — fixed at sign-in or switch. A request claimed into another
membership (an ``x-org-id`` header naming it) acts in THAT organization:
its queries are scoped there and the organization guards judge it there.
Handlers across five services read the session readers anyway — 34 sites —
so a member who administers one organization and is a plain member of
another was reported, and through ``has_org_perm`` / ``in_org_role``
authorized, with the first one's rights inside the second (multi_tenant let
such a caller rewrite the second organization's comments).

What the rule is. ``hyperdjango.orgs.request_org_roles(request)`` and
``request_has_org_perm(request, codename)`` — the organization guards' own
decisions — are how a handler asks. Under ``services/``:

* no Python attribute access named ``org_roles``, ``org_permissions``,
  ``has_org_perm`` or ``in_org_role`` (a dict key such as a session
  payload's ``"org_roles"`` is a string, not an attribute, and is not
  judged);
* no template reading them off ``user`` / ``request.user``.

The allowlist is empty and stays that way.
"""

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

SESSION_READERS = frozenset(
    {"org_roles", "org_permissions", "has_org_perm", "in_org_role"}
)
"""The session's active-organization readers."""

_TEMPLATE_READ = re.compile(
    r"\b(?:request\.)?user\.(org_roles|org_permissions|has_org_perm|in_org_role)\b"
)


@dataclass(frozen=True, slots=True)
class Read:
    """One active-organization read under ``services/``."""

    path: str
    line: int
    name: str


def python_reads(source: str, path: str) -> list[Read]:
    """Every attribute access in ``source`` named a session reader."""
    return [
        Read(path, node.lineno, node.attr)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr in SESSION_READERS
    ]


def template_reads(source: str, path: str) -> list[Read]:
    """Every ``user.<session reader>`` a template reads."""
    return [
        Read(path, source.count("\n", 0, match.start()) + 1, match.group(1))
        for match in _TEMPLATE_READ.finditer(source)
    ]


def _service_reads() -> list[Read]:
    tracked = repo_files(REPO_ROOT)
    found: list[Read] = []
    for path in sorted(shipped(SERVICES, "*")):
        if path not in tracked or not path.is_file():
            continue
        relative = path.relative_to(SERVICES).as_posix()
        if path.suffix == ".py":
            source = read_source(path)
            if source is not None:
                found.extend(python_reads(source, relative))
        elif path.suffix == ".html" and "templates" in path.parts:
            source = read_source(path)
            if source is not None:
                found.extend(template_reads(source, relative))
    return found


def test_services_read_the_acting_organization() -> None:
    offenders = [f"services/{r.path}:{r.line} {r.name}" for r in _service_reads()]
    assert offenders == [], (
        "a service asks for the caller's rights in the organization the request "
        "acts in — request_org_roles(request) / request_has_org_perm(request, "
        "codename) — never the session's ACTIVE organization's "
        "(user.org_roles / .org_permissions / .has_org_perm / .in_org_role):\n  "
        + "\n  ".join(offenders)
    )


def test_the_gate_sees_a_read() -> None:
    source = (
        "def admin(request):\n"
        "    roles = request.user.org_roles\n"
        "    return request.user.has_org_perm('x') or user.in_org_role('admin')\n"
        "payload = {'org_roles': session['org_roles']}\n"
    )
    assert [(r.line, r.name) for r in python_reads(source, "x.py")] == [
        (2, "org_roles"),
        (3, "has_org_perm"),
        (3, "in_org_role"),
    ]
    page = "<p>{{ user.org_roles|join(', ') }}</p>\n{{ me.org_roles }}\n"
    assert [(r.line, r.name) for r in template_reads(page, "t.html")] == [
        (1, "org_roles")
    ]
