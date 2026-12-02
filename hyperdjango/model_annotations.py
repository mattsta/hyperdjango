"""
The one reader of what a model's columns were annotated as.

What type a column was declared with, whether that type admits None, and the
``Annotated`` metadata stripped from it. The DDL generator, the migration
extractor, the query compiler's NULL-aware negation, REST, forms, fixtures and
the admin all ask these questions; the answers must agree, so there is one
reader.

It is a leaf — it imports nothing of the ORM — so the query compiler, which
the model layer is built on, can ask it at module top. The model layer
re-exports every name here, so ``from hyperdjango.models import
declared_annotations`` keeps working.
"""

import functools
import operator
import re
import types
import typing
from typing import TypeForm

from hyperdjango.immortal_compat import immortal
from hyperdjango.validation.core.model import is_classvar_annotation


def _annotation_is_nullable(ann) -> bool:
    """Check if a type annotation allows None (e.g., int | None, Optional[str]).

    Handles the same three annotation shapes ``_annotation_pg_key`` resolves: a real
    PEP 604 ``X | None`` union, a ``typing.Union``/``Optional`` form, AND a PEP 563 STRING
    annotation (``"int | None"``, ``"Optional[str]"``) produced by
    ``from __future__ import annotations``. Without the string handling, nullability and
    type inference disagree on future-annotations models — the same two-build-path drift
    the round-1 type-fidelity fix closed for ``_field_to_sql_type``.
    """
    if ann is None:
        return True
    # dynamic-attr: introspecting a typing construct — ``__origin__`` exists only on generic aliases / Union forms, not on plain type annotations
    origin = getattr(ann, "__origin__", None)
    # Handle Union types: int | None has __origin__ = types.UnionType
    if origin is types.UnionType:
        return type(None) in ann.__args__
    # Handle typing.Optional / typing.Union
    if origin is typing.Union:
        return type(None) in ann.__args__
    # PEP 563 string annotation — detect `| None` / Optional[...] / Union[..., None].
    if isinstance(ann, str):
        text = ann.strip()
        # Optional[X] always permits None.
        for prefix in ("typing.Optional[", "Optional["):
            if text.startswith(prefix) and text.endswith("]"):
                return True
        # A `| None` alternative anywhere in a PEP 604 union string.
        if "|" in text:
            parts = [p.strip().strip("'\"") for p in text.split("|")]
            if "None" in parts or "NoneType" in parts:
                return True
        # Union[..., None] / typing.Union[..., None].
        for prefix in ("typing.Union[", "Union["):
            if text.startswith(prefix) and text.endswith("]"):
                inner = text[len(prefix) : -1]
                members = [m.strip().strip("'\"") for m in inner.split(",")]
                if "None" in members or "NoneType" in members:
                    return True
        return False
    return False


def declared_annotations(model_cls) -> dict[str, object]:
    """Every annotation a model's columns can come from, nearest class last.

    A class's own ``__annotations__`` holds only what its own body declared. A
    column contributed by an abstract parent — ``TimestampMixin``'s
    ``created_at`` and ``updated_at``, an ownership or soft-delete mixin's
    columns — lives in the parent's, and the subclass's ``__annotations__``
    does not inherit it.

    A ``ClassVar`` is dropped. It is the one annotation a column CANNOT come
    from: it declares a typed class attribute and the metaclass makes no field
    for it. That is the rule this function exists to state once — a reader that
    walked the raw annotations itself applied its own version of it, and the
    admin's version was to have none, so annotating a mixin's tenant kind made
    the admin render a form field for it and answer 400 on every edit.

    This is the reader. A caller wanting to know a model's COLUMNS reads
    ``_meta.fields``; a caller wanting the declared TYPE of one of them reads
    it here, by name.
    """
    annotations: dict[str, object] = {}
    for klass in reversed(model_cls.__mro__):
        # __annotations__ may be provided by a descriptor rather than sitting
        # in __dict__ (BaseModel does this), so read it as an attribute.
        # dynamic-attr: a class in the MRO need not carry __annotations__ at all
        # annotations-walk: this IS the model-annotation reader every other
        # caller goes through, so the walk itself has to live somewhere
        annotations.update(getattr(klass, "__annotations__", {}))
    return {
        name: strip_annotated(annotation)
        for name, annotation in annotations.items()
        if not is_classvar_annotation(annotation)
    }


def strip_annotated(annotation: TypeForm[object]) -> TypeForm[object]:
    """The column TYPE an annotation declares, with ``Annotated`` metadata removed.

    ``Annotated[dict[str, str], check_settings]`` is a ``dict[str, str]``
    column that also carries a validator; the validator is the validation
    engine's business (it reads the full hints itself) and the column's type,
    nullability and every other type decision here is the wrapped type's. The
    metadata is removed wherever it sits — the whole annotation, a member of a
    union (``Annotated[str, f] | None``), nested ``Annotated`` — and from a
    PEP 563 string annotation by the same rule applied to its text. Without
    this every type reader saw ``Annotated`` itself, matched no mapping, and a
    JSON column was created as TEXT.
    """
    if isinstance(annotation, str):
        return _strip_annotated_text(annotation)
    if typing.get_origin(annotation) is typing.Annotated:
        return strip_annotated(typing.get_args(annotation)[0])
    if typing.get_origin(annotation) is typing.Union or isinstance(
        annotation, types.UnionType
    ):
        members = typing.get_args(annotation)
        stripped = tuple(strip_annotated(m) for m in members)
        if any(s is not m for s, m in zip(stripped, members, strict=True)):
            return functools.reduce(operator.or_, stripped)
    return annotation


_ANNOTATED_TEXT_RE = immortal(re.compile(r"(?:typing\.)?Annotated\["))


def _strip_annotated_text(text: str) -> str:
    """``Annotated[X, meta]`` → ``X`` throughout a string annotation.

    Each occurrence is replaced by its first top-level argument, found by
    bracket depth so a generic argument (``dict[str, int]``) is kept whole.
    Text with no ``Annotated[`` is returned unchanged; text whose brackets do
    not close is returned unchanged too — it names no type this reader can
    improve on, and the caller's own fallback applies.
    """
    while (match := _ANNOTATED_TEXT_RE.search(text)) is not None:
        depth = 1
        first_end: int | None = None
        i = match.end()
        while i < len(text) and depth:
            ch = text[i]
            if ch in "[(":
                depth += 1
            elif ch in "])":
                depth -= 1
            elif ch == "," and depth == 1 and first_end is None:
                first_end = i
            i += 1
        if depth:
            return text
        inner_end = first_end if first_end is not None else i - 1
        text = text[: match.start()] + text[match.end() : inner_end].strip() + text[i:]
    return text
