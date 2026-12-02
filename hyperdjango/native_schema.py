"""Describe a validation model to the native pre-GIL body validator.

The native server can check a request body in Zig, on the worker thread, before
the request ever competes for the GIL — so a body that is certainly wrong is
answered without acquiring the interpreter at all, and the check itself runs in
parallel across every worker. This module builds the descriptor that tells it
what to check.

**The native pass is a filter, never the authority.** It runs before the Python
validator and must therefore reject only what the Python validator would
certainly reject too; anything it is not sure about it passes through, and
Python decides. A native pass that rejected something Python accepts would turn
a valid request into a 400 that no application code could explain, which is
strictly worse than not having the feature.

**And a refusal it does make is Python's refusal.** The native pass checks
every field it describes and reports every failure, keyed and worded as the
Python validator keys and words it — a nested model's field by its dotted path
(``contact.email``), a list element's by its index (``items.0.email``), a list
element that is not a mapping under the list's own name (``Item 0: Expected
Contact or dict, got int``). A client reads the same ``errors`` map whichever
layer refused the body, for every failure the native pass checks.

That rule is what shapes the mapping, and it is narrower than the descriptor
format can express. A constraint is emitted only where the Zig check is
implied by the Python one, with the Python message:

* **required** — a field with no default must be present ("Field required").
  A field carrying an alias is skipped entirely: it is readable under a name
  the native pass does not know, so its absence means nothing.

* **null** — a JSON null is a value; a field whose annotation does not admit
  ``None`` refuses it by its type ("Expected str, got NoneType"), one that does
  (``nullable``) takes it.

* **str / bool / list** — these three are the types the Python validator checks
  with a plain ``isinstance`` and no coercion, so "not a string" means the same
  thing on both sides.

  ``int`` and ``float`` are deliberately absent even though the format has them.
  The Python validator accepts a whole-valued float for an ``int`` field (``5.0``
  becomes ``5``) and an int for a ``float`` field, while the native check wants
  the JSON type exactly — so a body Python would accept could be turned away.
  ``dict`` is absent for the opposite reason: the Python validator does not
  type-check it at all, so any native check would be new.

* **a nested model** — a field annotated with a model (or ``Model | None``) is
  an object whose own fields are described by the model's own schema, built by
  these same rules; a value that is not an object is refused as Python refuses
  it ("Expected Contact or dict, got int"). A model that refers back to itself
  is described down to the first repetition and no further.

* **a list of models** — ``list[Model]`` is an array whose every element is
  checked against the model's schema.

* **string length** — only when the Python validator measures the very string
  the body carries: no whitespace stripping and no case conversion is
  configured (stripping shortens the value before Python measures it, and
  ``"ß".upper()`` is two characters where the body sent one). Both count code
  points, as ``len()`` does.

* **control characters** — a ``str`` field refuses NUL and the C0 controls
  other than TAB, LF and CR (``refused_text_message``), and the native pass
  refuses the same ones (``"control_chars": "refuse"``). Under
  ``allow_control_chars=True``, or when the field strips whitespace (some C0
  controls are whitespace, and a stripped one is never refused), only NUL is
  certain to be refused, so only NUL is (``"nul"``).

A model whose ``mode="before"`` model validator may rewrite the whole mapping
before any field is read is described with no fields at all, and a field that
has a field validator of its own is not described: what the body holds is not
what Python checks. Numeric bounds, patterns and item types of scalar lists are
not emitted: each either rides on a type the mapping refuses, or has a
Python-side transformation between the raw JSON and the value the constraint is
applied to.

Everything omitted here still gets validated. It gets validated in Python, on
the other side of the GIL, exactly as it always was.
"""

from __future__ import annotations

import types
import typing
from dataclasses import dataclass, field
from typing import TypeForm

from hyperdjango.native import fast_json_dumps
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.fields import FieldInfo
from hyperdjango.validation.core.model import fold_constraints

# The descriptor's names for the types the native validator understands. Only
# the three whose Python check is a bare isinstance appear here; see the module
# docstring for why int, float and dict do not.
_NATIVE_TYPE_NAMES: frozendict[type, str] = frozendict(
    {
        str: "str",
        bool: "bool",
        list: "array",
    }
)

_NONE_TYPE = type(None)

# A type name the descriptor carries per field, for a nested model.
_OBJECT = "object"
_ARRAY = "array"
_ANY = "any"


@dataclass(slots=True)
class NativeField:
    """One field as the native validator sees it."""

    name: str
    type_name: str = _ANY
    required: bool = False
    # Whether a JSON null is a value this field holds.
    nullable: bool = True
    min_length: int | None = None
    max_length: int | None = None
    # "refuse" (NUL + C0 but TAB/LF/CR), "nul", or None for no check.
    control_chars: str | None = None
    # The model an object field holds, or a list field's elements are.
    schema: NativeSchema | None = None
    items_schema: NativeSchema | None = None

    def to_descriptor(self) -> NativeDescriptor:
        out: NativeDescriptor = {
            "name": self.name,
            "type": self.type_name,
            "required": self.required,
            "nullable": self.nullable,
        }
        if self.min_length is not None:
            out["min_length"] = self.min_length
        if self.max_length is not None:
            out["max_length"] = self.max_length
        if self.control_chars is not None:
            out["control_chars"] = self.control_chars
        if self.schema is not None:
            out["schema"] = self.schema.to_descriptor()
        if self.items_schema is not None:
            out["items_schema"] = self.items_schema.to_descriptor()
        return out

    @property
    def checks_anything(self) -> bool:
        """Whether this field can refuse any value."""
        return (
            self.required
            or self.type_name != _ANY
            or self.min_length is not None
            or self.max_length is not None
            or self.control_chars is not None
        )


# The descriptor the native registration entry point reads: scalar settings,
# and the nested schemas of object and array fields.
type NativeDescriptor = dict[
    str, str | bool | int | list[NativeDescriptor] | NativeDescriptor
]


@dataclass(slots=True)
class NativeSchema:
    """A model as the native validator sees it: a name and its fields."""

    name: str
    fields: list[NativeField] = field(default_factory=list)

    @property
    def checks_anything(self) -> bool:
        """Whether this schema would reject any body at all.

        A schema whose every field is optional and untyped is a per-request cost
        with no possible verdict, so callers skip attaching it. A nested
        field is typed, so a schema with one checks something.
        """
        return any(f.checks_anything for f in self.fields)

    def to_descriptor(self) -> NativeDescriptor:
        return {
            "name": self.name,
            "fields": [f.to_descriptor() for f in self.fields],
        }

    def to_json(self) -> str:
        """The descriptor as the native registration entry point takes it.

        Decoded from the serializer's bytes because the entry point takes a str:
        it is read once at registration, never per request, so the round trip
        costs nothing that matters and keeps the FFI signature honest.
        """
        return fast_json_dumps(self.to_descriptor()).decode()


@dataclass(frozen=True, slots=True)
class _Shape:
    """What an annotation says to the native pass."""

    type_name: str
    allows_none: bool
    # The model an object field holds, or a list's elements are.
    model: type[BaseModel] | None = None


def _is_model(annotation: TypeForm[object]) -> bool:
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def _is_aliased(constraints: list[object]) -> bool:
    """Whether the field is readable under a name other than its own.

    An aliased field arrives in the body under a key the descriptor does not
    name, so the native pass would read it as absent.
    """
    for c in constraints:
        if isinstance(c, FieldInfo) and (
            c.alias is not None or c.validation_alias is not None
        ):
            return True
    return False


def _shape(annotation: TypeForm[object]) -> _Shape:
    """Map an annotation to what the native pass checks of its value.

    An annotation the mapping cannot vouch for becomes ``"any"``, which asks the
    native pass to check nothing about the value's type.
    """
    origin = typing.get_origin(annotation)

    if origin in (typing.Union, types.UnionType):
        args = typing.get_args(annotation)
        allows_none = _NONE_TYPE in args
        non_none = [a for a in args if a is not _NONE_TYPE]
        if len(non_none) != 1:
            # A genuine multi-member union: the Python validator passes those
            # through unchecked, so the native pass must too.
            return _Shape(_ANY, allows_none)
        inner = _shape(non_none[0])
        return _Shape(inner.type_name, allows_none, inner.model)

    if origin is list:
        args = typing.get_args(annotation)
        # list[Model]: every element is checked against the model's schema.
        # Any other element type: the container is checked, the items are not.
        if len(args) == 1 and _is_model(args[0]):
            return _Shape(_ARRAY, False, args[0])
        return _Shape(_ARRAY, False)

    if origin is not None:
        return _Shape(_NATIVE_TYPE_NAMES.get(origin, _ANY), False)

    if _is_model(annotation):
        return _Shape(_OBJECT, False, annotation)

    if isinstance(annotation, type):
        # bool before int would matter if int were in the table; it is not, but
        # the lookup is exact rather than by subclass either way.
        return _Shape(_NATIVE_TYPE_NAMES.get(annotation, _ANY), False)

    return _Shape(_ANY, False)


def build_native_schema(
    model_cls: type[BaseModel],
    _within: frozenset[type[BaseModel]] = frozenset(),
) -> NativeSchema:
    """Describe ``model_cls`` for the native pre-GIL validator.

    Only the checks the native pass can make without ever disagreeing with the
    Python validator are included — see the module docstring. ``_within`` is
    the chain of models this one is nested in, so a model that holds itself is
    described once and its repetition left to Python.
    """
    schema = NativeSchema(name=model_cls.__name__)
    # A before-validator of the model is handed the whole mapping and may
    # return another: no field of the body is what Python reads.
    if model_cls.__dhi_model_validators_before__:
        return schema
    within = _within | {model_cls}
    field_validated = model_cls.__dhi_field_validator_funcs__
    config = model_cls.model_config

    for name, data in model_cls.__dhi_fields__.items():
        constraints: list[object] = list(data["constraints"])
        if _is_aliased(constraints) or name in field_validated:
            continue

        shape = _shape(data["annotation"])
        native = NativeField(
            name=name,
            type_name=shape.type_name,
            required=bool(data["required"]),
            nullable=shape.allows_none,
        )

        if shape.model is not None:
            if shape.model in within:
                # The model repeats inside itself: the field is checked as far
                # as this repetition and no further, which is no type at all.
                native.type_name = _ANY
            elif shape.type_name == _OBJECT:
                native.schema = build_native_schema(shape.model, within)
            else:
                native.items_schema = build_native_schema(shape.model, within)

        if native.type_name == "str":
            # The same folding the Python validator compiles the field from,
            # model config included.
            folded = fold_constraints(constraints, config)
            # The length Python measures is of the string after its
            # transformations; the body's string is the one it measures only
            # when there are none.
            strips = folded.strip_whitespace
            if not (strips or folded.to_lower or folded.to_upper):
                native.min_length = folded.min_length
                native.max_length = folded.max_length
            # NUL is refused under every declaration; the other C0 controls
            # only where Python is certain to refuse them too.
            native.control_chars = (
                "nul" if strips or folded.allow_control_chars else "refuse"
            )

        schema.fields.append(native)

    return schema
