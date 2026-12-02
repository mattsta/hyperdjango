"""Validation gate: no bundled service reads ``request.api_principal``.

Five services branched on ``request.api_principal`` to answer questions the
request's identity already answers: whether the caller came by key or by
session (``"via": "api_key" if request.api_principal is not None else
"session"``), which member it acts as, what roles it holds in the
organization. ``OrgAPIKeyAuth`` assigns the key's principal to ``request.user``
as well, and every principal type — ``User``, ``SessionUser``,
``AnonymousUser``, ``UserKeyPrincipal``, ``OrgPrincipal`` — answers ``id`` and
``via`` (a ``PrincipalVia``), and the caller's roles and permissions in the
organization the request acts in come from ``request_org_roles`` /
``request_has_org_perm`` (gate ``test_services_read_the_acting_org``), so the
second path only restates the first and drifts from it: a service-account key (no
member behind it) read as ``"api_key"`` in one service and was refused as
"not bound to a member" in another.

``request.api_principal`` stays a platform seam (the organization resolver,
metering, audit and guard read it). Under ``services/`` any attribute named
``api_principal`` is refused. The allowlist is empty and stays that way.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"


@dataclass(frozen=True, slots=True)
class Read:
    """One ``.api_principal`` access under ``services/``."""

    path: str
    line: int


def reads_in(source: str, path: str) -> list[Read]:
    """Every ``.api_principal`` attribute ``source`` touches."""
    return [
        Read(path, node.lineno)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Attribute) and node.attr == "api_principal"
    ]


def _service_reads() -> list[Read]:
    tracked = repo_files(REPO_ROOT)
    found: list[Read] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(reads_in(source, path.relative_to(SERVICES).as_posix()))
    return found


def test_no_service_reads_the_api_principal() -> None:
    offenders = [f"services/{r.path}:{r.line}" for r in _service_reads()]
    assert offenders == [], (
        "a service reads the caller from request.user — its id and via "
        "(PrincipalVia: session, api_key, service, anonymous), and its roles "
        "through request_org_roles — never from request.api_principal:\n  "
        + "\n  ".join(offenders)
    )


def test_the_gate_sees_a_read() -> None:
    source = (
        "def whoami(request):\n"
        "    principal = request.api_principal\n"
        "    return 'api_key' if request.api_principal is not None else 'session'\n"
    )
    assert [r.line for r in reads_in(source, "x.py")] == [2, 3]
    clean = "def whoami(request):\n    return request.user.via\n"
    assert reads_in(clean, "y.py") == []
