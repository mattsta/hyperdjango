"""A rule document as JSON, and its digest (plan D23, row F1).

The TEXT is what an author writes and what is stored (row F4 keeps it
verbatim, comments and all); this is the document's structured PROJECTION —
what the API answers with, what an explanation points into, and what the
digest is taken over. Every node is ``{"type": <class name>, <field>: …}``
in field order; enums are their values, a number is its exact decimal
string, a tuple a list. Positions (``span``, ``compare=False`` on the model)
are left out unless asked for, so two texts that parse to equal documents —
whatever their whitespace, comments, parentheses or ``2.50`` against ``2.5``
— have the same canonical bytes and the same :func:`digest`.

Nothing is decoded from JSON: text is the one way in, so there is one parser
and one set of bounds.
"""

from dataclasses import fields
from decimal import Context, Decimal

from hyperdjango.canonical import content_digest
from hyperdjango.enums import Enum
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager.rules import model
from services.hyperpager.rules.model import (
    NUMBER_DIGITS_MAX,
    Action,
    DayRange,
    Document,
    Expr,
    FieldPath,
    Rule,
    Section,
    Span,
    Value,
)

type Node = Document | Section | Rule | Expr | Action | Value | FieldPath | DayRange
type _Leaf = str | int | bool | Decimal | Enum | None

_NODE_TYPES: tuple[type[Node], ...] = (
    model.Document,
    model.Section,
    model.Rule,
    model.Str,
    model.Num,
    model.Duration,
    model.Word,
    model.ListV,
    model.FieldPath,
    model.Compare,
    model.Exists,
    model.DayRange,
    model.Window,
    model.Not,
    model.And,
    model.Or,
    model.Always,
    model.Suppress,
    model.SetField,
    model.Route,
    model.Label,
    model.PageVia,
    model.Quiet,
    model.LevelBehaviour,
)

# Each node type's value fields, in declaration order (``span`` excluded:
# it is ``compare=False``, not part of the value).
_FIELDS: frozendict[type[Node], tuple[str, ...]] = frozendict(
    {t: tuple(f.name for f in fields(t) if f.compare) for t in _NODE_TYPES}
)


_EXACT = Context(prec=NUMBER_DIGITS_MAX + 2)
"""Wide enough for every digit a rule's number may have: normalising under
it never rounds (the default context's 28 digits would make two different
30-digit numbers one)."""


def _number(value: Decimal) -> str:
    """One spelling per number: ``2.50`` and ``2.5`` are the same rule, and
    no two different numbers share one."""
    if value.is_zero():
        return "0"
    return format(value.normalize(_EXACT), "f")


def _encode(
    value: Node | tuple[Node | str, ...] | _Leaf | Span, spans: bool
) -> JSONValue:
    match value:
        case bool() | int() | str() | None:
            return value
        case Decimal():
            return _number(value)
        case Enum():
            return value.value
        case tuple():
            return [_encode(item, spans) for item in value]
        case Span():
            return [value.line, value.column, value.end_line, value.end_column]
        case _:
            return _node(value, spans)


def _node(node: Node, spans: bool) -> JSONObject:
    kind = type(node)
    out: JSONObject = {"type": kind.__name__}
    for name in _FIELDS[kind]:
        # dynamic-attr: the field names come from dataclasses.fields() of each node type (the _FIELDS table), one generic encoder instead of one per type
        out[name] = _encode(getattr(node, name), spans)
    if spans and kind is not model.Document and kind is not model.DayRange:
        out["span"] = _encode(node.span, spans)
    return out


def to_json(document: Document, *, spans: bool = False) -> JSONObject:
    """``document`` as JSON (with each node's ``[line, column]`` when
    ``spans``)."""
    return _node(document, spans)


def digest(document: Document) -> str:
    """The content digest of ``document``'s value (its JSON's canonical
    form, :func:`hyperdjango.canonical.content_digest`): what a decision
    trace and an audit record name a rule set's content by."""
    return content_digest(to_json(document))


__all__ = ["Node", "digest", "to_json"]
