"""Gate: every writer of a limit header spells its name lower-case.

HTTP field names are case-insensitive, but ``Response.headers`` and
``HTTPException.headers`` are plain dicts: a lookup is exact. The platform's
spelling is lower-case — both wire serializers emit it, and every platform
reader looks a header up so (``set_ratelimit_headers`` asks ``"ratelimit" in
headers`` before merging a limiter's policy into a list a refusal already
wrote; the idempotency replay filter). A writer that spelled ``RateLimit`` or
``Retry-After`` was invisible to those readers and left the fold on the wire
to repair it. ``ratelimit_client.refusal_headers`` is the one writer of a
refusal's limit headers and ``retry_after_value`` the one spelling of its
wait; this gate keeps every other writer agreeing with them.

The scan reads ``hyperdjango/**/*.py`` and ``services/**/*.py`` for a string
literal naming ``retry-after``, ``ratelimit``, ``ratelimit-policy`` or an
``x-ratelimit-*`` field in a non-lower-case spelling, used as a dict-literal
key or as the subscript of an assignment (``headers["Retry-After"] = ...``).
Reads (``headers.get(...)``) and prose are not writes and are not scanned. A
file writing to a container that is not the platform's (Django's
``HttpResponse``, which folds case itself) goes in ``ALLOWED`` with that
reason.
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

#: The limit headers' names, any case.
_LIMIT_HEADER = re.compile(
    r"\A(?:retry-after|ratelimit|ratelimit-policy|x-ratelimit-[a-z-]+)\Z",
    re.IGNORECASE,
)

#: (repo-relative path) -> why its spelling is not the platform's to decide.
ALLOWED: dict[str, str] = {
    "hyperdjango/serving/django_middleware.py": (
        "writes Django's HttpResponse, whose header map is case-insensitive "
        "and spelled by Django"
    ),
}


@dataclass(frozen=True, slots=True)
class SpellingSite:
    path: str
    line: int
    name: str


def _key_literal(node: ast.expr | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def misspelled_writes_in(source: str, rel: str) -> list[SpellingSite]:
    """Every limit-header write in one module not spelled lower-case."""
    tree = ast.parse(source, filename=rel)
    written: list[ast.expr] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            written.extend(k for k in node.keys if k is not None)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Store):
            written.append(node.slice)
    sites: list[SpellingSite] = []
    for key in written:
        name = _key_literal(key)
        if name is None or not _LIMIT_HEADER.match(name) or name == name.lower():
            continue
        sites.append(SpellingSite(rel, key.lineno, name))
    return sites


def misspelled_writes(path: Path) -> list[SpellingSite]:
    source = read_source(path)
    if source is None:
        return []
    return misspelled_writes_in(source, path.relative_to(REPO_ROOT).as_posix())


def _all_sites() -> list[SpellingSite]:
    files = sorted(
        [
            *shipped((REPO_ROOT / "hyperdjango"), "*.py"),
            *shipped((REPO_ROOT / "services"), "*.py"),
        ]
    )
    return [site for path in files for site in misspelled_writes(path)]


def test_every_limit_header_write_is_lower_case() -> None:
    offenders = [site for site in _all_sites() if site.path not in ALLOWED]
    assert not offenders, (
        "limit headers written in a spelling the platform's readers do not "
        "look up (write lower-case; a refusal's headers come from "
        "ratelimit_client.refusal_headers, a bare wait from retry_after_value):\n"
        + "\n".join(f"  {s.path}:{s.line}  {s.name!r}" for s in offenders)
    )


def test_allowlist_holds_only_live_entries() -> None:
    live = {site.path for site in _all_sites()}
    stale = sorted(path for path in ALLOWED if path not in live)
    assert not stale, f"allowlisted files with no misspelled limit header: {stale}"


def test_the_scan_sees_a_misspelled_write() -> None:
    source = (
        'A = {"Retry-After": "3"}\n'
        'B = {"retry-after": "3"}\n'
        'h["RateLimit-Policy"] = p\n'
        'h["ratelimit"] = r\n'
        'v = h.get("Retry-After")\n'
        'C = {"X-RateLimit-Remaining": "0", "Content-Type": "x"}\n'
    )
    found = misspelled_writes_in(source, "probe.py")
    assert [(s.line, s.name) for s in found] == [
        (1, "Retry-After"),
        (3, "RateLimit-Policy"),
        (6, "X-RateLimit-Remaining"),
    ], found
