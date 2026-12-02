"""Validation gate: a bundled service boots through the platform's verbs.

Eighteen services wrote the same prologue by hand: a ``TokenEngine`` over
``SigningKey(secret=get_setting("SESSION_SIGNING_KEY"), version=1)`` and a
``SessionAuth(secret=..., token_engine=...)``, with the key version a literal
in each, so rotating the session key was a code edit in every service and
signed everyone out. Fourteen passed ``HyperAdmin(secret_key=get_setting(
"ADMIN_SECRET"))``, which is the admin's own default. Five registered an
``@app.on_startup`` hook calling ``set_db(app.db)`` so models and the
organizations layer would share one ``Database``. The platform now owns each:
``SessionAuth.from_settings()`` keys sessions from ``SESSION_SIGNING_KEYS``
(else ``SECRET_KEY``), the admin reads ``ADMIN_SECRET`` itself, and the
application's startup makes ``app.db`` the process default.

Three rules over every module git counts under ``services/``, with NO
allowlist:

1. No ``TokenEngine(...)``, ``SigningKey(...)`` or ``SessionAuth(...)`` call:
   session authentication is ``SessionAuth.from_settings(...)``, and signing
   keys come from the settings (``api_key_signing_keys``,
   ``session_signing_keys``), never a constructor call in a service.
2. No ``secret_key=get_setting("ADMIN_SECRET")`` argument: it restates the
   default.
3. No ``set_db(app.db)``: the startup already made it the default.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: Constructors a service may not call: the platform builds these from settings.
_HAND_BUILT = frozenset({"TokenEngine", "SigningKey", "SessionAuth"})


@dataclass(frozen=True, slots=True)
class Offence:
    """One place a service hand-builds what the platform boots."""

    path: str
    line: int
    shape: str


def _is_admin_secret(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "get_setting"
        and len(node.args) == 1
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "ADMIN_SECRET"
    )


def _is_app_db(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "db"
        and isinstance(node.value, ast.Name)
        and node.value.id == "app"
    )


def offences_in(source: str, path: str) -> list[Offence]:
    """Every hand-built bootstrap step ``source`` contains."""
    found: list[Offence] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        callee = node.func
        if isinstance(callee, ast.Name) and callee.id in _HAND_BUILT:
            found.append(Offence(path, node.lineno, f"{callee.id}(...)"))
        if (
            isinstance(callee, ast.Name)
            and callee.id == "set_db"
            and len(node.args) == 1
            and _is_app_db(node.args[0])
        ):
            found.append(Offence(path, node.lineno, "set_db(app.db)"))
        found.extend(
            Offence(path, node.lineno, 'secret_key=get_setting("ADMIN_SECRET")')
            for keyword in node.keywords
            if keyword.arg == "secret_key" and _is_admin_secret(keyword.value)
        )
    return found


def _service_offences() -> list[Offence]:
    tracked = repo_files(REPO_ROOT)
    found: list[Offence] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(offences_in(source, str(path.relative_to(SERVICES))))
    return found


def test_the_detector_finds_each_shape() -> None:
    source = (
        "engine = TokenEngine(keys=[SigningKey(secret='s', version=1)])\n"
        "auth = SessionAuth(secret='s', token_engine=engine)\n"
        "good = SessionAuth.from_settings()\n"
        "admin = HyperAdmin(app, secret_key=get_setting('ADMIN_SECRET'))\n"
        "set_db(app.db)\n"
        "set_db(other)\n"
    )
    shapes = sorted(o.shape for o in offences_in(source, "x.py"))
    assert shapes == [
        "SessionAuth(...)",
        "SigningKey(...)",
        "TokenEngine(...)",
        'secret_key=get_setting("ADMIN_SECRET")',
        "set_db(app.db)",
    ], shapes


def test_no_service_hand_builds_its_bootstrap() -> None:
    offending = [f"services/{o.path}:{o.line}: {o.shape}" for o in _service_offences()]
    assert not offending, (
        "a service hand-builds what the platform boots — use "
        "SessionAuth.from_settings(), leave HyperAdmin's secret to the "
        "ADMIN_SECRET setting, and let the startup install app.db:\n  "
        + "\n  ".join(offending)
    )
