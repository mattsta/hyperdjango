"""Gate: a URL someone else wrote is fetched by ``hyperdjango.outbound``.

The platform had two SSRF-guarded fetchers. ``hyperdjango.net.safe_get``
validated a URL and then let httpx resolve the name again at connect time --
the DNS-rebinding gap its own docstring admitted -- and compared the body with
``max_bytes`` only after downloading all of it. ``hyperdjango.outbound.request``
resolves once, judges every address (``webhooks.resolve_target``), connects to
the judged address (``webhooks.connect_pinned``) and bounds the body while
reading it. ``safe_get`` is gone; ``outbound.request`` is the one fetcher.

Refused in ``hyperdjango/`` and ``services/``:

* importing an HTTP client library that resolves and connects by itself --
  ``httpx``, ``requests``, ``aiohttp``, ``urllib3``, ``httpcore`` -- anywhere
  but the modules named in ``_CLIENT_LIBRARY_OWNERS`` (the OAuth2 providers:
  fixed provider URLs, not a URL a request supplied);
* importing ``urllib.request`` (``urlopen`` follows redirects and resolves the
  name itself) outside the modules named in ``_URLOPEN_OWNERS``, each of which
  talks to an endpoint an operator configured, never to a request's URL;
* a function named ``safe_get``: the retired validate-then-fetch.

``http.client`` is not refused: it dials the host and port its caller names
(the doctor's scrape of the app's own ``/metrics``, the test harness's local
servers) and never follows anything.

The behaviour (rebinding refused, connect-to-the-judged-address, the body
bounded while read) is proven by ``scripts/test_outbound.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")

_CLIENT_LIBRARIES = frozenset({"httpx", "requests", "aiohttp", "urllib3", "httpcore"})

#: Modules that may import a client library, and why.
_CLIENT_LIBRARY_OWNERS: dict[str, str] = {
    "hyperdjango/auth/oauth2.py": "token and userinfo calls to fixed provider URLs",
}

#: Modules that may import urllib.request, and why.
_URLOPEN_OWNERS: dict[str, str] = {
    "hyperdjango/serviceclient.py": "an internal service the operator configured",
    "hyperdjango/services_runner.py": "probes a bundled service it started on localhost",
    "hyperdjango/telemetry/sinks/otlp.py": "the operator's OTLP collector endpoint",
}


def _imported_modules(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module is not None and node.level == 0:
        if node.module == "urllib" and any(a.name == "request" for a in node.names):
            return ["urllib.request"]
        return [node.module]
    return []


def violations_in(source: str, label: str) -> list[str]:
    """Every out-of-place HTTP client import and every ``safe_get``."""
    tree = ast.parse(source, filename=label)
    found: list[str] = []
    for node in ast.walk(tree):
        for module in _imported_modules(node):
            root = module.split(".", 1)[0]
            if root in _CLIENT_LIBRARIES and label not in _CLIENT_LIBRARY_OWNERS:
                found.append(f"{label}:{node.lineno}: import {module}")
            if module == "urllib.request" and label not in _URLOPEN_OWNERS:
                found.append(f"{label}:{node.lineno}: import urllib.request")
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
            and node.name == "safe_get"
        ):
            found.append(f"{label}:{node.lineno}: def safe_get (validate-then-fetch)")
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            source = read_source(path)
            if source is None:
                continue
            out += violations_in(source, str(path.relative_to(REPO_ROOT)))
    return out


def test_the_gate_refuses_a_second_fetcher() -> None:
    """The detector, on planted source."""
    assert violations_in("import httpx\n", "a.py")
    assert violations_in("from httpx import AsyncClient\n", "b.py")
    assert violations_in("import requests\n", "c.py")
    assert violations_in("import urllib.request\n", "d.py")
    assert violations_in("from urllib import request\n", "e.py")
    assert violations_in("async def safe_get(url):\n    return url\n", "f.py")
    assert not violations_in("import httpx\n", "hyperdjango/auth/oauth2.py")
    assert not violations_in("import urllib.request\n", "hyperdjango/serviceclient.py")
    assert not violations_in("import http.client\nimport urllib.parse\n", "g.py")


def test_owners_still_exist() -> None:
    """A named owner that is gone is a stale exemption."""
    missing = [
        name
        for name in (*_CLIENT_LIBRARY_OWNERS, *_URLOPEN_OWNERS)
        if not (REPO_ROOT / name).is_file()
    ]
    assert not missing, f"drop the exemption for: {missing}"


def test_outbound_fetches_go_through_the_platform() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} second fetcher(s). Fetch a URL someone else wrote with "
        "hyperdjango.outbound.request (resolved once, the judged address "
        "dialled, the body bounded while read):\n" + "\n".join(found)
    )
