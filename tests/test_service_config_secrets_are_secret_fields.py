"""Validation gate: a credential in a service's site config is a SecretField.

A service keeps the credentials it owns (a hub token, an upstream key) in its
``SiteConfig`` subclass. As a plain ``str`` field with a value in source, a
production process booted on whatever the source committed and nothing said
so. ``SecretField`` makes ``load_site_config`` refuse, with DEBUG off, a
committed, placeholder or short value by the variable's name, and keeps the
value out of the config's repr.

The rule, over every ``config.py`` git counts under ``services/``, with NO
allowlist: a class-level field annotated ``str`` whose name ends in
``token``, ``secret``, ``password``, ``api_key`` or ``signing_key`` is
declared with ``SecretField(...)``. File paths (``..._file``) and URLs are
not credentials and are not matched.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402

SERVICES = REPO_ROOT / "services"

_CREDENTIAL = re.compile(r"(?:token|secret|password|api_key|signing_key)\Z")


def plain_credentials(source: str, path: str) -> list[str]:
    """``path:line: Class.field`` for each credential field not a SecretField."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        for statement in node.body:
            if not (
                isinstance(statement, ast.AnnAssign)
                and isinstance(statement.target, ast.Name)
                and isinstance(statement.annotation, ast.Name)
                and statement.annotation.id == "str"
                and _CREDENTIAL.search(statement.target.id)
            ):
                continue
            value = statement.value
            if (
                isinstance(value, ast.Call)
                and isinstance(value.func, ast.Name)
                and value.func.id == "SecretField"
            ):
                continue
            found.append(
                f"{path}:{statement.lineno}: {node.name}.{statement.target.id}"
            )
    return found


def test_the_detector_finds_a_plain_credential() -> None:
    source = (
        "class C(SiteConfig):\n"
        "    hub_token: str = ''\n"
        "    upstream_key_file: str = ''\n"
        "    manager_url: str = ''\n"
        "    signing_secret: str = SecretField()\n"
    )
    assert plain_credentials(source, "x.py") == ["x.py:2: C.hub_token"]


def test_service_credentials_are_secret_fields() -> None:
    tracked = repo_files(REPO_ROOT)
    offending: list[str] = []
    for path in sorted(SERVICES.glob("*/config.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        offending.extend(plain_credentials(source, str(path.relative_to(REPO_ROOT))))
    assert not offending, (
        "a service site-config credential is a plain str; declare it with "
        "hyperdjango.site_config.SecretField so production refuses a committed "
        "or placeholder value:\n  " + "\n  ".join(offending)
    )
