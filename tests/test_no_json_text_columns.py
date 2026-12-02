"""Gate: a JSON document is a JSON column, never text a reader re-parses.

Hyperticket kept nine documents — an organization's business hours and
holidays, custom-field schemas and values, saved-view filters and columns,
mentioned user ids, member metadata — in ``str`` columns defaulting to
``"[]"`` or ``"{}"``; the task queue kept a task's arguments and result as
text; the platform's admin audit log kept its diff as text. Each reader then
parsed the text and chose its own failure mode: the SLA engine swallowed a
failed parse and fell back to the default week, so an organization's hours
could be silently ignored. Lists and dicts round-trip through model columns
(a ``dict[...]``/``list[...]`` annotation is a JSONB column read back as the
document written), so the text shape has no reason left to exist.

Two rules, over the platform (``hyperdjango/``) and the bundled services
(``services/``):

* no model field (a class whose ``Meta`` names a ``table``) is annotated
  ``str`` with a default that is a JSON array or object literal — such a
  field is a document declared as text;
* no service passes a model field's value to a JSON codec
  (``json.loads``/``json.dumps``, ``fast_json_loads``/``fast_json_dumps``):
  ``codec(x.<field>)`` where ``<field>`` is a column some service model
  declares is a document stored as text, or a document re-encoded to be
  stored as text.

A genuine string protocol — text a person types into a form, a payload
measured for a byte cap — passes the value through a local name at the edge
and is not flagged. ``_ALLOWED`` names any site that must stay, with why;
it only shrinks.
"""

import ast
import json
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

ROOTS = ("hyperdjango", "services")

#: The JSON codecs a document stored as text is read or written through.
_CODECS = frozenset(
    {"loads", "dumps", "fast_json_loads", "fast_json_dumps", "json_dumps_bind"}
)

#: (path relative to the repo, field name) → why the site stays. Only shrinks.
_ALLOWED: dict[tuple[str, str], str] = {
    ("services/hypersecret/provision.py", "metadata"): (
        "the operator's --metadata command-line argument: JSON text typed at a "
        "shell, parsed once where the argument is read — an argparse "
        "attribute that shares its name with a column, not the column"
    ),
}


@dataclass(frozen=True, slots=True)
class Site:
    path: str
    line: int
    name: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.name}"


def _is_model(node: ast.ClassDef) -> bool:
    """A class whose nested ``Meta`` assigns ``table`` — a database model."""
    for item in node.body:
        if isinstance(item, ast.ClassDef) and item.name == "Meta":
            for stmt in item.body:
                if isinstance(stmt, ast.Assign) and any(
                    isinstance(t, ast.Name) and t.id == "table" for t in stmt.targets
                ):
                    return True
    return False


def _is_str_annotation(annotation: ast.expr) -> bool:
    if isinstance(annotation, ast.Name):
        return annotation.id == "str"
    if isinstance(annotation, ast.BinOp) and isinstance(annotation.op, ast.BitOr):
        return _is_str_annotation(annotation.left) or _is_str_annotation(
            annotation.right
        )
    return False


def _default_of(value: ast.expr | None) -> ast.expr | None:
    """The default a field declaration gives: ``Field(default=...)`` or bare."""
    if isinstance(value, ast.Call):
        for keyword in value.keywords:
            if keyword.arg == "default":
                return keyword.value
        return None
    return value


def _is_json_container_literal(node: ast.expr | None) -> bool:
    if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
        return False
    text = node.value.strip()
    if not text.startswith(("[", "{")):
        return False
    try:
        json.loads(text)
    except ValueError:
        return False
    return True


def model_fields(tree: ast.Module) -> list[tuple[str, ast.AnnAssign]]:
    """(class name, field) for every annotated field of every model in ``tree``."""
    fields: list[tuple[str, ast.AnnAssign]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and _is_model(node):
            fields.extend(
                (node.name, item)
                for item in node.body
                if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name)
            )
    return fields


def text_documents(tree: ast.Module, path: str) -> list[Site]:
    """Model fields annotated ``str`` whose default is a JSON array/object."""
    return [
        Site(path, field.lineno, f"{cls}.{field.target.id}")
        for cls, field in model_fields(tree)
        if _is_str_annotation(field.annotation)
        and _is_json_container_literal(_default_of(field.value))
    ]


def _codec_name(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr if func.attr in _CODECS else None
    if isinstance(func, ast.Name):
        return func.id if func.id in _CODECS else None
    return None


def codec_reads(tree: ast.Module, path: str, columns: frozenset[str]) -> list[Site]:
    """``codec(x.<column>)`` calls: a model field's value through a JSON codec."""
    found: list[Site] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and _codec_name(node.func) is not None
            and node.args
            and isinstance(node.args[0], ast.Attribute)
            and node.args[0].attr in columns
        ):
            found.append(Site(path, node.lineno, node.args[0].attr))
    return found


def _sources(root: str) -> list[tuple[str, ast.Module]]:
    tracked = repo_files(REPO_ROOT)
    parsed: list[tuple[str, ast.Module]] = []
    for file in sorted(shipped((REPO_ROOT / root), "*.py")):
        if file not in tracked:
            continue
        source = read_source(file)
        if source is None:
            continue
        parsed.append((file.relative_to(REPO_ROOT).as_posix(), ast.parse(source)))
    return parsed


def test_no_model_declares_a_document_as_text() -> None:
    offenders = [
        str(site)
        for root in ROOTS
        for path, tree in _sources(root)
        for site in text_documents(tree, path)
        if (site.path, site.name.rsplit(".", 1)[-1]) not in _ALLOWED
    ]
    assert offenders == [], (
        "a document is a JSON column: annotate the field dict[...] or list[...] "
        "(it is JSONB and reads back as the document), not str with a JSON "
        "literal default:\n" + "\n".join(offenders)
    )


def _service_of(path: str) -> str:
    """``services/<name>/...`` -> ``<name>``."""
    return path.split("/")[1]


def _service_columns(
    services: list[tuple[str, ast.Module]],
) -> dict[str, frozenset[str]]:
    """Each service's own model columns. A site is judged against its own
    service's models: a name another service's model happens to use (an SNS
    envelope's ``message``, a CLI runner's ``output``) is not a column here."""
    columns: dict[str, set[str]] = {}
    for path, tree in services:
        columns.setdefault(_service_of(path), set()).update(
            field.target.id for _cls, field in model_fields(tree)
        )
    return {name: frozenset(found) for name, found in columns.items()}


def _service_codec_reads(services: list[tuple[str, ast.Module]]) -> list[Site]:
    columns = _service_columns(services)
    return [
        site
        for path, tree in services
        if not exempt(REPO_ROOT / path, "test_no_json_text_columns")
        for site in codec_reads(tree, path, columns[_service_of(path)])
    ]


def test_no_service_parses_a_model_field_through_a_json_codec() -> None:
    offenders = [
        str(site)
        for site in _service_codec_reads(_sources("services"))
        if (site.path, site.name) not in _ALLOWED
    ]
    assert offenders == [], (
        "a model field that holds a document is a JSON column the ORM reads and "
        "writes as the document; a service does not json.loads/dumps it:\n"
        + "\n".join(offenders)
    )


def test_the_detectors_find_the_shapes_they_name() -> None:
    source = (
        "class Org(Model):\n"
        "    class Meta:\n"
        "        table = 'orgs'\n"
        "    hours: str = Field(default='{}')\n"
        "    tags: str | None = '[]'\n"
        "    name: str = Field(default='[draft]')\n"
        "    kept: dict[str, int] = Field(default_factory=dict)\n"
        "class Form(ValidatedModel):\n"
        "    raw: str = VField(default='{}')\n"
        "def read(s):\n"
        "    return json.loads(s.hours), fast_json_dumps(s.name), json.loads(raw)\n"
    )
    tree = ast.parse(source)
    assert [s.name for s in text_documents(tree, "x.py")] == ["Org.hours", "Org.tags"]
    columns = frozenset(f.target.id for _c, f in model_fields(tree))
    assert [s.name for s in codec_reads(tree, "x.py", columns)] == ["hours", "name"]


def test_the_allowlist_names_only_live_sites() -> None:
    live = {
        (site.path, site.name) for site in _service_codec_reads(_sources("services"))
    }
    stale = sorted(key for key in _ALLOWED if key not in live)
    assert stale == [], f"allowlisted sites that no longer exist: {stale}"
