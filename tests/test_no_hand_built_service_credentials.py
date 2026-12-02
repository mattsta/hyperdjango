"""Gate: a bundled service holds credentials only through the platform's mixins.

Two services that other services call built service-to-service identity by
hand — a ``SignedAPIKeyMixin`` identity model with its own signing keys and a
certificate-fingerprint column, a wrapper around
``hyperdjango.identity.resolve_identity``, their own grant cache, gate and
access log — and the copies drifted apart in grammar, audit outcomes and what
a leaked token could be done about. ``hyperdjango.auth.service_identity`` is
that chain once, and a key a person or an organization holds has its own
platform mixin (``UserAPIKeyMixin``, the organization key model).

So the scan walks every module under ``services/`` and refuses three shapes:
importing ``SignedAPIKeyMixin`` (a service's key model is one of the platform
mixins built on it, never the raw base with keys of its own); importing
``resolve_identity`` or ``ResolvedIdentity`` from ``hyperdjango.identity``
(the service-identity authority resolves callers); and declaring a
``cert_fingerprint`` field (certificate pinning lives on
``ServiceIdentityMixin``). There is no allowlist.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_SERVICES = REPO_ROOT / "services"

#: Names a service may not import, by the module they come from.
_REFUSED_IMPORTS: dict[str, frozenset[str]] = {
    "hyperdjango.signing": frozenset({"SignedAPIKeyMixin"}),
    "hyperdjango.identity": frozenset({"resolve_identity", "ResolvedIdentity"}),
}


def _credential_sites(source: str) -> list[tuple[int, str]]:
    """``(line, what)`` for every hand-built credential shape in ``source``."""
    sites: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module in _REFUSED_IMPORTS:
            refused = _REFUSED_IMPORTS[node.module]
            for alias in node.names:
                if alias.name in refused:
                    sites.append((node.lineno, f"imports {node.module}.{alias.name}"))
        elif isinstance(node, ast.Attribute) and node.attr == "SignedAPIKeyMixin":
            sites.append((node.lineno, "names SignedAPIKeyMixin"))
        elif isinstance(node, ast.ClassDef):
            for stmt in node.body:
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == "cert_fingerprint"
                ):
                    sites.append((stmt.lineno, "declares a cert_fingerprint field"))
    return sites


def test_the_scan_recognises_every_shape() -> None:
    source = (
        "from hyperdjango.signing import SignedAPIKeyMixin, api_key_signing_keys\n"
        "from hyperdjango.identity import resolve_identity as _resolve\n"
        "from hyperdjango.identity import require_scope\n"
        "import hyperdjango.signing as signing\n"
        "class Key(signing.SignedAPIKeyMixin):\n"
        "    cert_fingerprint: str = Field(default='')\n"
    )
    assert sorted(line for line, _ in _credential_sites(source)) == [1, 2, 5, 6]


def test_no_service_hand_builds_a_service_credential() -> None:
    offenders: list[str] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        source = read_source(path)
        if source is None:
            continue
        for line, what in _credential_sites(source):
            offenders.append(f"services/{path.relative_to(_SERVICES)}:{line} {what}")
    assert offenders == [], (
        "hold service credentials through hyperdjango.auth.service_identity "
        "(ServiceIdentityMixin / ServiceIdentityAuth), UserAPIKeyMixin or the "
        "organization key model instead of building one:\n" + "\n".join(offenders)
    )
