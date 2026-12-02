"""Validation gate: a model's columns are read from its metadata, not its annotations.

A model class is declared with annotations, and the model metaclass turns those
annotations into columns — applying rules as it goes. A ``ClassVar`` is typed
class state and gets no column. A ``ManyToManyField`` is a junction table and
gets no column. A name starting with an underscore is not a field. The result
of applying those rules is ``_meta.fields``, and that is the platform's answer
to "what are this model's columns".

Any other reader that walks ``__annotations__`` itself is applying its own
version of those rules, which means there are now two answers and they can
disagree. That is not hypothetical here. The admin panel enumerated a model's
annotations and asked ``_meta`` about each one; when tenancy started declaring
its tenant kind as a ``ClassVar`` on the mixin, the metaclass correctly made no
column for it and the admin — which had no ClassVar rule — rendered a form
field for it, posted it back, and tried to write it. Every tenant edit and
every "save as new" answered 400, on every model in every multi-tenant service.

So the rule: a reader that wants a model's COLUMNS reads ``_meta.fields``; a
reader that wants the declared TYPE of one of them calls
``models.declared_annotations`` and looks it up by name. Neither touches
``__annotations__``.

This gate finds every raw read of ``__annotations__`` in ``hyperdjango/``. Three
kinds of site are legitimate and say so:

* the validation engine, which COMPILES annotations into models and is the
  layer this rule is stated on behalf of — exempt by directory;
* a site that genuinely must, carrying ``# annotations-walk: <why>`` in the
  comment block above it, where the why must explain what makes it not a model;
* a handful of structural sites in files listed below with their reason,
  because the reason is a property of the function rather than a note in it.

Anything else fails, and the fix is one of the two readers named above.
"""

import ast
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

_PACKAGE = Path(__file__).resolve().parent.parent / "hyperdjango"

# The annotation compiler. Everything under it turns annotations INTO models
# and validators; it has no _meta to read instead, because it is what builds
# the metadata other layers read.
_COMPILER = ("validation/",)

# Structural sites, by "<file>::<enclosing function>". Each is a function whose
# whole job is to answer the annotation question for everyone else, so the
# reason belongs to the function rather than to a line inside it. A new entry
# needs a reason of that kind.
_ALLOWED = {
    # The model metaclass's one walk over a class body: this IS the walk that
    # produces _meta.fields, applying the ClassVar / M2M / underscore rules as
    # it goes, for abstract, single-table and concrete models alike.
    "models.py::_own_field_metas": (
        "the model metaclass's field walk, which is what builds _meta.fields"
    ),
    # A request handler's parameter types, for dependency injection. A handler
    # is a function, not a model; there is no _meta behind it.
    "app.py::_inject_services": (
        "a request handler's parameters are not a model's columns"
    ),
}

_MARKER = re.compile(r"#\s*annotations-walk:\s*(?P<why>\S.*)")


def _sources() -> list[Path]:
    return sorted(p for p in shipped(_PACKAGE, "*.py"))


def _relative(path: Path) -> str:
    return str(path.relative_to(_PACKAGE))


def _reads(tree: ast.AST) -> list[tuple[int, str]]:
    """Every read of a ``__annotations__`` mapping, as (line, source text).

    Three spellings, so an author cannot step around the gate by choosing a
    different one: the attribute (``cls.__annotations__``), the name passed to
    a call (``getattr(cls, "__annotations__", {})``, ``d.get("__annotations__")``)
    and the subscript (``cls.__dict__["__annotations__"]``). A dict LITERAL with
    an ``"__annotations__"`` key is not a read — that is a class namespace being
    built — and is deliberately not matched.
    """
    found: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "__annotations__":
            found.append((node.lineno, ast.unparse(node)))
        elif isinstance(node, ast.Call):
            for argument in node.args:
                if (
                    isinstance(argument, ast.Constant)
                    and argument.value == "__annotations__"
                ):
                    found.append((node.lineno, ast.unparse(node)))
                    break
        elif isinstance(node, ast.Subscript):
            index = node.slice
            if isinstance(index, ast.Constant) and index.value == "__annotations__":
                found.append((node.lineno, ast.unparse(node)))
    return found


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """Map every line inside a function body to that function's name."""
    owner: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end = node.end_lineno or node.lineno
            for line in range(node.lineno, end + 1):
                owner[line] = node.name
    return owner


def _marked(lines: list[str], lineno: int) -> bool:
    """Is there an ``annotations-walk`` marker attached to this line?

    On the line itself, or anywhere in the contiguous comment block directly
    above it — so a multi-line reason reads as one paragraph.
    """
    if _MARKER.search(lines[lineno - 1]):
        return True
    cursor = lineno - 2
    while cursor >= 0:
        stripped = lines[cursor].strip()
        if not stripped.startswith("#"):
            return False
        if _MARKER.search(stripped):
            return True
        cursor -= 1
    return False


def _offenders() -> list[str]:
    offenders: list[str] = []
    for path in _sources():
        relative = _relative(path)
        if relative.startswith(_COMPILER):
            continue
        text = path.read_text(encoding="utf-8")
        if "__annotations__" not in text:
            continue
        lines = text.splitlines()
        tree = ast.parse(text)
        owners = _enclosing_functions(tree)
        for lineno, source in _reads(tree):
            key = f"{relative}::{owners.get(lineno, '<module>')}"
            if key in _ALLOWED:
                continue
            if _marked(lines, lineno):
                continue
            offenders.append(f"{relative}:{lineno}: {source}")
    return offenders


def test_no_reader_walks_a_models_annotations():
    offenders = _offenders()
    assert not offenders, (
        "a model's columns come from _meta.fields and a column's declared type "
        "from models.declared_annotations(model). Walking __annotations__ "
        "directly re-decides what counts as a column, and the second answer is "
        "the one that is wrong — a ClassVar rendered as an admin form field "
        "made every tenant edit answer 400. Use the two readers, or explain "
        "what makes this not a model with `# annotations-walk: <why>`:\n\n"
        + "\n".join(offenders)
    )


def test_every_structural_carve_out_is_still_needed():
    """A function that stops reading annotations must leave the list."""
    live: set[str] = set()
    for path in _sources():
        relative = _relative(path)
        if relative.startswith(_COMPILER):
            continue
        text = path.read_text(encoding="utf-8")
        if "__annotations__" not in text:
            continue
        tree = ast.parse(text)
        owners = _enclosing_functions(tree)
        live.update(
            f"{relative}::{owners.get(lineno, '<module>')}"
            for lineno, _source in _reads(tree)
        )
    stale = sorted(set(_ALLOWED) - live)
    assert not stale, (
        f"these no longer read __annotations__ — drop them from _ALLOWED: {stale}"
    )


def test_every_marker_gives_a_reason():
    """``# annotations-walk:`` with nothing after it is not an explanation."""
    bare = re.compile(r"#\s*annotations-walk:\s*$")
    offenders: list[str] = []
    for path in _sources():
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if bare.search(line):
                offenders.append(f"{_relative(path)}:{lineno}")
    assert not offenders, (
        "an annotations-walk marker must say what makes this site not a model "
        f"read: {offenders}"
    )
