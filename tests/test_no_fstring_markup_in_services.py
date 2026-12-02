"""Gate: no bundled service builds HTML or JSON by splicing values into text.

hyperticket answered an htmx upload with
``Response.html(f"<div>Uploaded: {original_name} …</div>")``, where
``original_name`` is the multipart part's own ``filename=`` — a stored XSS for
anyone who could attach a file. The same handler, and a dozen others, wrote
``ActivityLog.detail`` as ``f'{{"attachment_added": "{original_name}"}}'``: a
quote in a filename or a tag name produced a document that was not JSON, or
was JSON the attacker shaped. websocket_chat and live_config built their
fragments the same way and escaped by hand, which is correct only for as long
as nobody adds a value and forgets the call.

The platform already has both answers. A fragment is a template, and the
template engine escapes every ``{{ value }}`` by default; a document is a
``dict`` stored in a JSONB column, where a value can only ever be a value.

The scan reads every module under ``services/`` and refuses:

- an f-string whose literal text holds an HTML tag and which interpolates a
  value;
- ``+``, ``%`` or ``.format`` applied to a string literal holding an HTML tag
  with a non-literal operand;
- an f-string whose literal text opens a JSON object (``{"``) and which
  interpolates a value.

``_NOT_YET_MIGRATED`` names the service another package is migrating; an entry
with nothing left to excuse fails too, so the list can only shrink.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_SERVICES = REPO_ROOT / "services"

#: An opening, closing or declaration tag: ``<div``, ``</td``, ``<!doctype``.
_TAG = re.compile(r"<[A-Za-z!/]")

#: Service directory -> why it still builds markup from text. To be emptied.
_NOT_YET_MIGRATED: dict[str, str] = {
    "hypernews": "its HTML fragments move into templates with its migration",
}


def _literal_text(node: ast.JoinedStr) -> str:
    return "".join(
        part.value
        for part in node.values
        if isinstance(part, ast.Constant) and isinstance(part.value, str)
    )


def _interpolates(node: ast.JoinedStr) -> bool:
    return any(isinstance(part, ast.FormattedValue) for part in node.values)


def _is_tagged_literal(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _TAG.search(node.value) is not None
    )


def _offending_lines(source: str) -> list[tuple[int, str]]:
    """``(line, reason)`` for every splice of a value into markup text."""
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr) and _interpolates(node):
            text = _literal_text(node)
            if _TAG.search(text):
                found.append((node.lineno, "f-string HTML"))
            elif text.lstrip().startswith('{"'):
                found.append((node.lineno, "f-string JSON"))
        elif isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Mod)):
            sides = (node.left, node.right)
            if any(_is_tagged_literal(side) for side in sides) and not all(
                isinstance(side, ast.Constant) for side in sides
            ):
                found.append((node.lineno, "HTML string concatenation"))
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "format"
            and _is_tagged_literal(node.func.value)
        ):
            found.append((node.lineno, "HTML str.format"))
    return found


def _scan() -> dict[str, list[str]]:
    """Service directory -> ``path:line: reason`` for each splice."""
    found: dict[str, list[str]] = {}
    for path in sorted(shipped(_SERVICES, "*.py")):
        if exempt(path, "test_no_fstring_markup_in_services"):
            continue
        source = read_source(path)
        if source is None:
            continue
        relative = path.relative_to(_SERVICES)
        for line, reason in _offending_lines(source):
            found.setdefault(relative.parts[0], []).append(
                f"services/{relative.as_posix()}:{line}: {reason}"
            )
    return found


def test_the_scan_recognises_every_splice_form() -> None:
    source = (
        'a = f"<div>{name}</div>"\n'
        'b = "<td>" + name\n'
        'c = "<p>%s</p>" % name\n'
        'd = "<li>{}</li>".format(name)\n'
        'e = f\'{{"k": "{name}"}}\'\n'
        'f = f"{a} < {b}"\n'
        'g = "<b>" + "</b>"\n'
        'h = f"total: {n}"\n'
    )
    assert [line for line, _ in _offending_lines(source)] == [1, 2, 3, 4, 5]


def test_no_service_splices_values_into_markup() -> None:
    offenders = [
        site
        for service, sites in sorted(_scan().items())
        if service not in _NOT_YET_MIGRATED
        for site in sites
    ]
    assert offenders == [], (
        "render HTML through a template (autoescaped) and store documents as a "
        "dict in a JSONB column — never splice a value into markup text:\n"
        + "\n".join(offenders)
    )


def test_the_allowlist_names_only_services_that_still_splice() -> None:
    found = _scan()
    stale = sorted(name for name in _NOT_YET_MIGRATED if name not in found)
    assert stale == [], (
        "these services no longer splice values into markup; remove them from "
        f"_NOT_YET_MIGRATED: {stale}"
    )
