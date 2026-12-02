"""
BaseModel implementation for dhi - Pydantic v2 compatible.

Provides a lightweight, high-performance BaseModel that validates data
on instantiation using type annotations and constraints.

Full Pydantic v2 API compatibility including:
- model_validate, model_validate_json, model_construct
- model_dump with all parameters (exclude, include, by_alias, exclude_unset, etc.)
- model_fields, model_fields_set, model_extra, model_computed_fields
- model_config (ConfigDict support)
- model_post_init hook
- Nested model validation
- computed_field and PrivateAttr support

Example:
    from typing import Annotated
    from dhi import BaseModel, Field, PositiveInt, EmailStr, ConfigDict

    class User(BaseModel):
        model_config = ConfigDict(frozen=True)

        name: Annotated[str, Field(min_length=1, max_length=100)]
        age: PositiveInt
        email: EmailStr
        score: Annotated[float, Field(ge=0, le=100)] = 0.0

    user = User(name="Alice", age=25, email="alice@example.com")
    print(user.model_dump())
"""

import annotationlib
import copy
import datetime
import enum
import json as _stdlib_json
import math
import re
import sys
import uuid
from collections.abc import (
    Callable,
    Iterator,
    Mapping,
    MutableMapping,
    MutableSequence,
    Sequence,
)
from collections.abc import Set as AbcSet
from dataclasses import dataclass
from decimal import Decimal
from types import UnionType
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    TypeVar,
    Union,
    get_type_hints,
)

from hyperdjango.native import fast_json_dumps, fast_json_loads, json_dumps_bind

try:
    from typing import Annotated, Self, get_args, get_origin
except ImportError:
    from typing import Annotated, get_args, get_origin

    Self = TypeVar("Self", bound="BaseModel")

# Native Zig extension for 10-100x faster validation
import contextlib
from typing import TypeForm, TypeVar

from hyperdjango import _hyperdjango_native as _dhi_native
from hyperdjango.conf import parse_bool
from hyperdjango.immortal import (
    bind,
    immortal,
    immortalize_values,
    object_setattr,
    pin_class,
    pin_closure,
    pin_frozen_value,
)
from hyperdjango.validation.core.coercion import (
    LAX_COERCIONS,
    Coerce,
    Incoming,
    LaxCoercion,
    coerce_bytes,
    dict_key_coercer,
    format_date,
    format_datetime,
    format_time,
    json_form,
    key_coercer,
    spelled_key_text,
)
from hyperdjango.validation.core.config import (
    ConfigDict,
    get_config_value,
)
from hyperdjango.validation.core.constraints import (
    AllowInfNan,
    DecimalPlaces,
    Ge,
    Gt,
    Le,
    Lt,
    MaxDigits,
    MaxLength,
    MinLength,
    MultipleOf,
    Pattern,
    Strict,
    StringConstraints,
    StripWhitespace,
    ToLower,
    ToUpper,
    UniqueItems,
)
from hyperdjango.validation.core.fields import _MISSING, FieldInfo
from hyperdjango.validation.core.functional_validators import (
    ComputedFieldInfo,
    PrivateAttr,
)
from hyperdjango.validation.core.validator import (
    ValidationError,
    ValidationErrors,
)

if TYPE_CHECKING:
    from hyperdjango.fields import CustomField

# Type variable for model methods returning Self
_T = TypeVar("_T", bound="BaseModel")

# Include/Exclude type alias matching Pydantic
IncEx = set[str] | dict[str, Any] | None

# Type code mapping for native validator
_TYPE_CODES = frozendict({int: 1, float: 2, str: 3, bool: 4, bytes: 5})


def _unwrap_optional(tp: TypeForm[object]) -> TypeForm[object]:
    """Unwrap ``Optional[X]`` to ``X``. Handles ``Union[X, None]``.

    Module level rather than a closure inside ``model_validate_strings``: it
    reads nothing from that call, so defining it there built a fresh function
    object on every string-shaped validation (form posts, query parameters)
    for no gain.
    """
    if get_origin(tp) is Union:
        non_none = [a for a in get_args(tp) if a is not type(None)]
        if len(non_none) == 1:
            return non_none[0]
    return tp


# Native type code 15 means "the value must be a dict": `PyDict_CheckExact`
# under strict, `PyDict_Check` otherwise — the check the Python validator makes
# for a `dict` / `dict[str, V]` field. It needs no class reference, so the
# per-field `validate_field` takes it as well.
_NATIVE_DICT_TYPE_CODE = 15

# Native type code 16 means "exact instances of a class pass, anything else goes
# through a coercer". The carrier slot holds `(exact_class_or_None, coercer)`,
# where the coercer is the SAME callable the Python validator calls (see
# `coercion.LAX_COERCIONS`), so the two paths accept and refuse the same inputs.
#
# What it keeps is eligibility. A field whose validator cannot compile natively
# lands on the nested/complex list, and one such field sets
# `__dhi_has_nested_fields__`, which clears `__dhi_full_native__` and demotes the
# ENTIRE class off the ultra-fast construction path. `created_at` and
# `updated_at` are declared on every model in this framework, and a datetime
# from the clock or the database is exactly a `datetime` — one pointer compare
# on the native side, the same cost as the unchecked form this replaced.
_NATIVE_COERCED_TYPE_CODE = 16

# Native type code 9 means "coerce to this enum class". The enum class itself
# rides in the spec's carrier slot, which also carries a nested model class — a
# type object either way, so the type code is what tells them apart.
_NATIVE_ENUM_TYPE_CODE = 9

# Native type codes 10-14 mean "a homogeneous collection", with the offset from
# the base naming the item type: 10 is a bare container that states no item
# type, and 11/12/13/14 are 10 plus the scalar code for int/float/str/bool. The
# CONTAINER class rides in the carrier slot, the same slot an enum class uses.
#
# Two reasons this matters more than the field count suggests. A parameterised
# collection validated its items in a Python loop, so `tags: list[str]` put its
# whole class on the nested/complex list and demoted it off the ultra-fast
# construction path — the same all-or-nothing rule that timestamps, enums and
# per-instance defaults used to trip. And the item types worth having are a
# short, closed set: a collection of models is already handled by its own type
# code, and a collection of anything else keeps the Python loop.
_NATIVE_COLLECTION_TYPE_CODE_BASE = 10

# The three containers whose element type the annotation can state and whose
# type the Python validator checks. `tuple` is deliberately absent: the Python
# validator extracts an item type only for these three, so a `tuple[str, ...]`
# field validates nothing today, and making it validate would be a change to
# what the annotation means rather than a change to how fast it is checked.
_NATIVE_COLLECTION_KINDS: frozendict[type, type] = frozendict(
    {
        list: list,
        set: set,
        frozenset: frozenset,
    }
)

# The item types the native collection validator knows. Anything else — a
# nested model, a Decimal, a union — keeps the class on the Python path.
_NATIVE_COLLECTION_ITEM_CODES: frozendict[type, int] = frozendict(
    {int: 1, float: 2, str: 3, bool: 4}
)

# Index of the nullable flag in the native constraints tuple. The Optional
# wrapper rewrites that one slot and leaves everything the inner field compiled
# exactly as it is.
_NULLABLE_SLOT = 14

# The sixteen slots the native validator reads by index, in its order:
# type code, strict, gt, ge, lt, le, multiple_of, min_length, max_length,
# allow_inf_nan, format_code, strip_whitespace, to_lower, to_upper, nullable,
# allow_control_chars. The bounds are the only slots that may be absent, and
# the flags are ints because the native side reads them with PyLong_AsLong.
NativeConstraintTuple = tuple[
    int,
    int,
    int | float | None,
    int | float | None,
    int | float | None,
    int | float | None,
    int | float | None,
    int | None,
    int | None,
    int,
    int,
    int,
    int,
    int,
    int,
    int,
]

# What a `str` field refuses in its value unless it declares
# `Field(allow_control_chars=True)`: the C0 controls other than TAB, LF and CR,
# and a lone surrogate. NUL cannot be stored in PostgreSQL text at all, so it
# reached the database and came back as a 500; the other controls are
# invisible, forge log lines, and are illegal in XML 1.0; a lone surrogate has
# no UTF-8 encoding, so no column and no JSON writer can hold it. TAB, LF and
# CR are ordinary text — every multi-line input carries them. The opt-out
# still refuses NUL and a lone surrogate, which no text column can hold under
# any declaration. The native validator makes the same decision over the
# value's UTF-8 bytes (`zig/src/model_validator.zig` `refuseText`).
_REFUSED_TEXT = immortal(re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]"))
_REFUSED_TEXT_ALLOWING_CONTROLS = immortal(re.compile("[\x00\ud800-\udfff]"))


def refused_text_message(value: str, allow_control_chars: bool) -> str | None:
    """Why a str field refuses ``value``, or None when it holds only text."""
    found = (
        _REFUSED_TEXT_ALLOWING_CONTROLS if allow_control_chars else _REFUSED_TEXT
    ).search(value)
    if found is None:
        return None
    char = found.group()
    if "\ud800" <= char <= "\udfff":
        return "String contains a lone surrogate, which is not valid Unicode text"
    # int-format: the refusal message of a value being rejected, never a served value
    return f"String contains control character U+{ord(char):04X}"


@dataclass(frozen=True, slots=True)
class NativeFieldPlan:
    """What one field contributes to its class's compiled native spec.

    `carrier` is what the native validator needs a reference to in order to do
    its job — an enum class it calls to coerce a raw scalar, the container
    class a collection field checks its value against, or for a coerced field
    the `(exact_class_or_None, coercer, spells_keys)` triple. A field that needs no such
    reference leaves it None. It is separate from the constraints tuple because
    that tuple is a fixed-width row of numbers the native side reads by index;
    an object reference has no slot there.
    """

    constraints: NativeConstraintTuple
    carrier: type | tuple[type | None, Coerce, bool] | None = None

    def as_nullable(self) -> NativeFieldPlan:
        """The same plan with None permitted — what the Optional wrapper needs."""
        return NativeFieldPlan(
            constraints=(
                self.constraints[:_NULLABLE_SLOT]
                + (1,)
                + self.constraints[_NULLABLE_SLOT + 1 :]
            ),
            carrier=self.carrier,
        )


def _enum_plan(enum_cls: type[enum.Enum]) -> NativeFieldPlan:
    """The plan for a field annotated as an enum: coerce, nothing else."""
    return NativeFieldPlan(
        constraints=(
            _NATIVE_ENUM_TYPE_CODE,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            1,
            0,
            0,
            0,
            0,
            0,
            0,
        ),
        carrier=enum_cls,
    )


def _collection_plan(
    container: type,
    item_code: int,
    min_length: int | None,
    max_length: int | None,
) -> NativeFieldPlan:
    """The plan for a `list[T]` / `set[T]` / `frozenset[T]` field.

    The container class rides in the carrier; the item type is folded into the
    type code. The only constraints that travel are the length bounds, and they
    mean ELEMENT COUNT — which is also what they mean on the Python side, since
    both apply them to `len(value)`. Every other slot is left at its neutral
    value because no other constraint can be applied to a collection: a `gt`
    against a list is not a comparison, and a caller declaring one is refused
    eligibility rather than having it silently ignored.
    """
    return NativeFieldPlan(
        constraints=(
            _NATIVE_COLLECTION_TYPE_CODE_BASE + item_code,
            0,
            None,
            None,
            None,
            None,
            None,
            min_length,
            max_length,
            1,
            0,
            0,
            0,
            0,
            0,
            0,
        ),
        carrier=container,
    )


def _coerced_plan(coercion: LaxCoercion) -> NativeFieldPlan:
    """The plan for a field whose type has a lax coercion: exact instances of
    the class pass natively, anything else is handed to the shared coercer.
    Coercion is the whole of the check, so every other slot is neutral."""
    return NativeFieldPlan(
        constraints=(
            _NATIVE_COERCED_TYPE_CODE,
            0,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            1,
            0,
            0,
            0,
            0,
            0,
            0,
        ),
        carrier=coercion.carrier,
    )


#: The mutable literal defaults an empty one of which is built fresh by its
#: own type — the object ``copy.deepcopy`` hands back for it.
_EMPTY_BUILT_BY_TYPE: frozenset[type] = frozenset({list, dict, set})


def fresh_default(default: Any) -> Any:
    """A fresh copy of a mutable literal default, for one instance.

    An empty ``list``/``dict``/``set`` (the exact type) is built by its type,
    which is what ``deepcopy`` produces for it; anything else is deep-copied.
    ``copy.deepcopy`` of even an empty list read 22 % of the machine's control
    at 24 threads, and a standard-path construction with one such default
    67 % against 108 % without it.
    """
    if not default and type(default) in _EMPTY_BUILT_BY_TYPE:
        return type(default)()
    return copy.deepcopy(default)


def _copied_default_factory(default: Any) -> Callable[[], Any]:
    """A factory producing a fresh copy of a mutable literal default.

    A `list`/`dict`/`set` written as a default is one object shared by the
    class, so it has to be copied per instance. Expressing that as a factory is
    what lets the native init produce it, which in turn is what keeps a field
    with such a default from demoting its whole class off the fast path.

    An empty one's factory is its type itself (a static builtin every thread
    calls freely); any other is a closure over ``copy.deepcopy`` and the
    default, pinned with its cells (``immortal.pin_closure``, rule 4).
    """
    if not default and type(default) in _EMPTY_BUILT_BY_TYPE:
        return type(default)
    deepcopy = copy.deepcopy

    def copied() -> Any:
        return deepcopy(default)

    return pin_closure(copied)


# Cache for compiled validators per class
_CLASS_VALIDATORS_CACHE: dict[type, dict[str, Any]] = {}


def _extract_constraints(annotation: TypeForm[object]) -> tuple[type, list[Any]]:
    """Extract base type and constraint metadata from an annotation.

    Handles:
    - Plain types: int, str, float
    - Annotated types: Annotated[int, Gt(gt=0), Le(le=100)]
    - FieldInfo in Annotated: Annotated[str, Field(min_length=1)]
    """
    origin = get_origin(annotation)
    if origin is Annotated:
        args = get_args(annotation)
        base_type = args[0]
        constraints = list(args[1:])
        # Recursively unwrap nested Annotated (e.g., PositiveInt used in Annotated)
        nested_origin = get_origin(base_type)
        if nested_origin is Annotated:
            nested_args = get_args(base_type)
            base_type = nested_args[0]
            constraints = list(nested_args[1:]) + constraints
        return base_type, constraints
    return annotation, []


def is_classvar_annotation(annotation: TypeForm[object]) -> bool:
    """Whether an annotation says the name is a CLASS attribute, not a field.

    ``ClassVar`` is the language's own way of writing "this name is typed, and
    it is not per-instance state". Every layer that turns annotations into
    something — this compiler into fields, the ORM metaclass into columns, the
    migration extractor into DDL — has to read it the same way, so it is read
    here, once.

    Two forms arrive. Evaluated, the annotation is ``typing.ClassVar`` itself
    (the bare form) or a subscripted ``ClassVar[T]``, whose ``get_origin`` is
    ``ClassVar``. Unevaluated, it is the source text — which is what a module
    using ``from __future__ import annotations`` leaves behind — and the only
    thing readable from text is the name it opens with: ``ClassVar``,
    ``typing.ClassVar``, or any other module alias ending in ``.ClassVar``.
    """
    if annotation is ClassVar or get_origin(annotation) is ClassVar:
        return True
    if isinstance(annotation, str):
        head = annotation.strip().split("[", 1)[0].strip()
        return head == "ClassVar" or head.endswith(".ClassVar")
    return False


def _is_basemodel_subclass(typ: TypeForm[object]) -> bool:
    """Whether an annotation names a declared model, i.e. a nested model field.

    Structural, not a probe: every declared model is built by `_ModelMeta`, so
    being an instance of that metaclass IS the property. `BaseModel` itself is
    excluded because it declares no fields — a field annotated as the bare base
    has nothing to validate against and stays a pass-through, which is the
    behaviour callers already depend on.

    Both names are module globals resolved when this runs, and the first call
    can only come from compiling a SUBCLASS of `BaseModel`: the metaclass
    returns early for `BaseModel` itself, before any field is compiled.
    """
    return isinstance(typ, _ModelMeta) and typ is not BaseModel


def _literal_member(values: tuple[Any, ...], item: Any) -> tuple[bool, Any]:
    """Whether ``item`` is one of the declared values, and which. Equal AND of
    the same type: ``True == 1`` and ``1.0 == 1``, and neither is
    ``Literal[1]``. (A flag, not a None result: ``Literal[None]`` matches.)"""
    item_type = type(item)
    for allowed in values:
        if type(allowed) is item_type and allowed == item:
            return True, allowed
    return False, None


def _literal_text(values: tuple[Any, ...]) -> str:
    return ", ".join(repr(v) for v in values)


@dataclass(frozen=True, slots=True)
class _LiteralCheck:
    """A ``Literal[...]`` field's membership check: the value is one of the
    declared values, or the field refuses it naming them.

    A ``Literal`` was read only by the JSON schema writer, and validation took
    the field for one that states nothing — ``format: Literal["sm1"]``
    accepted ``"sm0"``, or a number."""

    values: tuple[Any, ...]
    text: str

    def validate(self, value: Any, field_name: str) -> Any:
        found, member = _literal_member(self.values, value)
        if not found:
            raise ValidationError(
                field_name, f"Expected one of {self.text}, got {value!r}"
            )
        return member


def _coerce_literal_item(
    values: tuple[Any, ...], text: str, item: Incoming
) -> Incoming:
    """An element of a ``list[Literal[...]]``: one of the declared values."""
    found, member = _literal_member(values, item)
    if not found:
        raise ValueError(f"Expected one of {text}, got {item!r}")
    return member


@dataclass(frozen=True, slots=True)
class _CustomFieldCheck:
    """A custom field's own ``validate`` method, as the field's construction check.

    A :class:`~hyperdjango.fields.CustomField` writes down what it accepts once,
    in ``validate``, and that one declaration reaches the table as a column type.
    This adapter is how it also reaches construction, so the two halves of a
    custom field cannot say different things: a value the field refuses is
    refused at the moment every other field's invalid value is refused, carrying
    the field's own message — rather than surfacing much later as a driver error
    on INSERT, or, for a rule no column type can express, not surfacing at all.

    ``validate`` returns the CLEANED value and that value is what is kept, so the
    attribute an instance holds is the one the row would hold: a colour is
    lower-cased, a phone number has its separators removed, a duration given as a
    number of seconds becomes a ``timedelta``.

    The two-argument signature is the shape ``_build_validator`` calls a
    constraint object with. A ``CustomField`` does not know the name of the field
    it was attached to, so the name is supplied here, when the refusal is
    re-raised as the engine's own error type.
    """

    custom_field: CustomField

    def validate(self, value: Any, field_name: str) -> Any:
        try:
            return self.custom_field.validate(value)
        except ValueError as exc:
            raise ValidationError(field_name, str(exc)) from exc


@dataclass(slots=True)
class FoldedConstraints:
    """Every constraint a field declares, folded from all the places it can be
    declared — ``Field(...)``, ``Annotated`` metadata, ``annotated_types``
    objects, ``StringConstraints``, the model config — into one record.

    The one reading of a field's declaration. ``_build_validator`` compiles its
    checks from it, and the CHECK constraints a model's table carries
    (``hyperdjango.models.model_check_constraints``) are derived from it, so a
    bound means the same number in the validator and in the database.
    """

    gt: Any
    ge: Any
    lt: Any
    le: Any
    multiple_of: Any
    min_length: int | None
    max_length: int | None
    pattern_str: str | None
    strict: bool
    strip_whitespace: bool
    to_lower: bool
    to_upper: bool
    allow_inf_nan: bool
    max_digits: int | None
    decimal_places: int | None
    unique_items: bool
    allow_control_chars: bool
    custom_validators: list[Any]


def fold_constraints(
    constraints: Sequence[Any], config: ConfigDict | None
) -> FoldedConstraints:
    """Fold a field's constraint list into one :class:`FoldedConstraints`.

    A later declaration of the same constraint wins, as it always has.
    """
    gt = ge = lt = le = multiple_of = None
    min_length = max_length = None
    pattern_str = None
    strict = get_config_value(config, "strict", False)
    strip_whitespace = get_config_value(config, "str_strip_whitespace", False)
    to_lower = get_config_value(config, "str_to_lower", False)
    to_upper = get_config_value(config, "str_to_upper", False)
    allow_inf_nan = True
    max_digits = decimal_places = None
    unique_items = False
    allow_control_chars = False
    custom_validators: list[Any] = []

    for constraint in constraints:
        if isinstance(constraint, Gt):
            gt = constraint.gt
        elif isinstance(constraint, Ge):
            ge = constraint.ge
        elif isinstance(constraint, Lt):
            lt = constraint.lt
        elif isinstance(constraint, Le):
            le = constraint.le
        elif isinstance(constraint, MultipleOf):
            multiple_of = constraint.multiple_of
        elif isinstance(constraint, MinLength):
            min_length = constraint.min_length
        elif isinstance(constraint, MaxLength):
            max_length = constraint.max_length
        elif isinstance(constraint, Pattern):
            pattern_str = constraint.pattern
        elif isinstance(constraint, Strict):
            strict = constraint.strict
        elif isinstance(constraint, StripWhitespace):
            strip_whitespace = constraint.strip_whitespace
        elif isinstance(constraint, ToLower):
            to_lower = constraint.to_lower
        elif isinstance(constraint, ToUpper):
            to_upper = constraint.to_upper
        elif isinstance(constraint, AllowInfNan):
            allow_inf_nan = constraint.allow_inf_nan
        elif isinstance(constraint, MaxDigits):
            max_digits = constraint.max_digits
        elif isinstance(constraint, DecimalPlaces):
            decimal_places = constraint.decimal_places
        elif isinstance(constraint, UniqueItems):
            unique_items = constraint.unique_items
        elif isinstance(constraint, StringConstraints):
            # Unpack compound constraints
            if constraint.min_length is not None:
                min_length = constraint.min_length
            if constraint.max_length is not None:
                max_length = constraint.max_length
            if constraint.pattern is not None:
                pattern_str = constraint.pattern
            if constraint.strip_whitespace:
                strip_whitespace = True
            if constraint.to_lower:
                to_lower = True
            if constraint.to_upper:
                to_upper = True
            if constraint.strict:
                strict = True
        elif isinstance(constraint, FieldInfo):
            # Extract constraints from FieldInfo
            if constraint.gt is not None:
                gt = constraint.gt
            if constraint.ge is not None:
                ge = constraint.ge
            if constraint.lt is not None:
                lt = constraint.lt
            if constraint.le is not None:
                le = constraint.le
            if constraint.multiple_of is not None:
                multiple_of = constraint.multiple_of
            if constraint.min_length is not None:
                min_length = constraint.min_length
            if constraint.max_length is not None:
                max_length = constraint.max_length
            if constraint.pattern is not None:
                pattern_str = constraint.pattern
            if constraint.strict:
                strict = True
            if constraint.strip_whitespace:
                strip_whitespace = True
            if constraint.to_lower:
                to_lower = True
            if constraint.to_upper:
                to_upper = True
            if constraint.allow_inf_nan is not None:
                allow_inf_nan = constraint.allow_inf_nan
            if constraint.max_digits is not None:
                max_digits = constraint.max_digits
            if constraint.decimal_places is not None:
                decimal_places = constraint.decimal_places
            if constraint.unique_items:
                unique_items = True
            if constraint.allow_control_chars:
                allow_control_chars = True
            if constraint.custom_field is not None:
                custom_validators.append(_CustomFieldCheck(constraint.custom_field))
        elif hasattr(constraint, "validate") and callable(constraint.validate):
            # Custom validator object (e.g., _EmailValidator, _UrlValidator, etc.)
            custom_validators.append(constraint)
        elif callable(constraint):
            custom_validators.append(constraint)

    return FoldedConstraints(
        gt=gt,
        ge=ge,
        lt=lt,
        le=le,
        multiple_of=multiple_of,
        min_length=min_length,
        max_length=max_length,
        pattern_str=pattern_str,
        strict=bool(strict),
        strip_whitespace=bool(strip_whitespace),
        to_lower=bool(to_lower),
        to_upper=bool(to_upper),
        allow_inf_nan=bool(allow_inf_nan),
        max_digits=max_digits,
        decimal_places=decimal_places,
        unique_items=bool(unique_items),
        allow_control_chars=bool(allow_control_chars),
        custom_validators=custom_validators,
    )


# ── Container items ─────────────────────────────────────────────────────────
#
# What one element of a container is read as. A scalar field of an enum, a
# Decimal, a datetime or a UUID is coerced by its validator; the same type one
# level down — `list[Status]`, `dict[str, Decimal]`, `tuple[UUID, ...]` — used
# to be handed through as the raw value the caller sent, so `["zz"]` was
# accepted for a `list[Status]` and `["draft"]` stayed a list of strings that
# no member compares equal to. The coercers below give every element the rule
# its declared type already has as a field, recursively, so a container of
# containers is read to the bottom. Each raises ValueError with the element's
# position in front of the element's own message; the field's validator and
# the native init both turn that into the field's error, with the same text.
#
# The containers whose items were already checked by the item loop (and by the
# native collection codes) — a list, set or frozenset of int, float, str, bool
# or models — keep that path; everything else a container can hold is read
# here.

# The container origins an annotation can parameterise.
_CONTAINER_ORIGINS: tuple[type, ...] = (list, set, frozenset, tuple, dict, frozendict)

# The mappings a field's value may be read from: a frozendict (PEP 814) is not
# a dict subclass, and is a mapping wherever one is read.
_MAPPINGS: tuple[type, ...] = immortal((dict, frozendict))

# The item types the item loop and the native collection codes already read.
_LOOP_ITEM_TYPES: tuple[type, ...] = (int, float, str, bool)

# The containers a stored value comes back from as ANOTHER container — a
# sequence as a list (a JSON array and a PostgreSQL array alike), a frozendict
# as a dict (a JSON object) — so a column declared as one of them is read back
# through its coercer whatever its elements are.
_READ_BACK_AS_ANOTHER: tuple[type, ...] = (tuple, set, frozenset, frozendict)

# What a set or frozenset field accepts as its value: the JSON form of either
# is an array, which arrives as a list, and each of these holds the elements
# the field is made of.
_SET_SOURCES: tuple[type, ...] = (list, tuple, set, frozenset)


# Every element coercer below is a module function bound by
# ``immortal.bind``: a pinned closure whose cells are pinned with it. A
# coercer is built once per field and called per element per construction
# from every thread. As closures with ordinary cells a `list[Tone]` field
# read 30 % of the machine's control at 24 threads through the native init
# and 14 % through its field validator (rule 4); as pinned partials they
# scaled on 3.14, and on 3.15 a shared partial serialises its callers.


def _coerce_enum_item(
    enum_cls: type[enum.Enum],
    members: dict[Any, enum.Enum],
    name: str,
    item: Incoming,
) -> Incoming:
    """A member as is; a raw value the enum's constructor takes → its member
    — the value map first, the lookup the constructor itself makes first."""
    if type(item) is enum_cls:
        return item
    try:
        member = members.get(item)
    except TypeError:  # unhashable: the constructor names it
        member = None
    if member is not None:
        return member
    if isinstance(item, enum_cls):
        return item
    try:
        return enum_cls(item)
    except ValueError, TypeError:
        raise ValueError(f"Invalid {name} value: {item!r}") from None


def _enum_item_coercer(enum_cls: type[enum.Enum]) -> Coerce:
    """A member as is; a raw value the enum's constructor takes → its member."""
    return bind(
        _coerce_enum_item, enum_cls, enum_cls._value2member_map_, enum_cls.__name__
    )


def _coerce_lax_item(exact: type | None, inner: Coerce, item: Incoming) -> Incoming:
    """An exact instance as is; anything else through the type's coercer."""
    if exact is not None and type(item) is exact:
        return item
    return inner(item)


def _lax_item_coercer(lax: LaxCoercion) -> Coerce:
    """An exact instance as is; anything else through the type's coercer."""
    return bind(_coerce_lax_item, lax.exact, lax.coerce)


def _model_item_coercer(model_cls: type[BaseModel]) -> Coerce:
    """A model as is; a mapping → that model, its refusal a ValidationErrors
    naming the model's own fields."""
    return bind(_coerce_model_item, model_cls, model_cls.__name__)


def _coerce_model_item(
    model_cls: type[BaseModel], name: str, item: Incoming
) -> Incoming:
    """A model as is; a mapping → that model (``model_validate``'s own body,
    called without building a bound classmethod per element)."""
    if isinstance(item, model_cls):
        return item
    if not isinstance(item, _MAPPINGS):
        raise ValueError(f"Expected {name} or dict, got {type(item).__name__}")
    # The model's own refusal is raised as it is — its fields named relative
    # to the element — and each container level above names the element's
    # position in front of them (``_nested_errors``).
    try:
        return _model_validate(model_cls, item, False)
    except ValidationError as exc:
        raise ValidationErrors([exc]) from None


def _coerce_primitive_item(
    item_type: type, allow_control_chars: bool, item: Incoming
) -> Incoming:
    """The item loop's own rule for an int, float, str or bool element."""
    if item_type is int:
        if isinstance(item, int) and not isinstance(item, bool):
            return item
    elif item_type is float:
        if isinstance(item, (int, float)) and not isinstance(item, bool):
            return float(item)
    elif item_type is bool:
        if isinstance(item, bool):
            return item
    elif isinstance(item, str):
        refused = refused_text_message(item, allow_control_chars)
        if refused is not None:
            raise ValueError(refused)
        return item
    raise ValueError(f"Expected {item_type.__name__}, got {type(item).__name__}")


def _primitive_item_coercer(item_type: type, allow_control_chars: bool) -> Coerce:
    """The item loop's own rule for an int, float, str or bool element."""
    return bind(_coerce_primitive_item, item_type, allow_control_chars)


def _optional_item_coercer(inner: Coerce) -> Coerce:
    """None as is; anything else through ``inner``."""
    return bind(_validate_optional, inner)


def _coerce_constrained_item(validate: Coerce, item: Incoming) -> Incoming:
    """One element through the validator its own ``Annotated`` metadata
    builds; a refusal is the element's (the container names its index)."""
    try:
        return validate(item)
    except ValidationError as exc:
        raise ValueError(exc.message) from None


def _constrained_item_coercer(item_type: Any) -> Coerce | None:
    """The reader of an ``Annotated`` element that carries metadata — a
    pattern, a length, a bound, a callable — or None when it carries none.

    The element is read by the validator the same annotation builds as a
    field, so ``list[Annotated[str, Field(pattern=...)]]`` holds every
    element to the pattern exactly as ``key: Annotated[str, Field(...)]``
    holds one value. Dropping the metadata and reading the bare type would
    accept every element the constraint exists to refuse."""
    base, constraints = _extract_constraints(item_type)
    if not constraints:
        return None
    return bind(_coerce_constrained_item, _build_validator("item", base, constraints))


def _item_coercer(item_type: Any, allow_control_chars: bool) -> Coerce | None:
    """How one element declared as ``item_type`` is read, or None when the
    declaration states nothing an element could be checked against (``Any``,
    a TypeVar, a union of several types)."""
    if get_origin(item_type) is Annotated:
        constrained = _constrained_item_coercer(item_type)
        if constrained is not None:
            return constrained
        item_type = get_args(item_type)[0]
    if isinstance(item_type, type):
        if issubclass(item_type, enum.Enum):
            return _enum_item_coercer(item_type)
        if item_type in _LOOP_ITEM_TYPES:
            return _primitive_item_coercer(item_type, allow_control_chars)
        if item_type is bytes:
            return coerce_bytes
        if _is_basemodel_subclass(item_type):
            return _model_item_coercer(item_type)
        if item_type in _CONTAINER_ORIGINS:
            return _container_coercer(item_type, (), allow_control_chars)
        lax = LAX_COERCIONS.get(item_type)
        if lax is not None:
            return _lax_item_coercer(lax)
        return None
    origin = get_origin(item_type)
    if origin is Literal:
        values = get_args(item_type)
        return bind(_coerce_literal_item, values, _literal_text(values))
    if origin is Union:
        members = [a for a in get_args(item_type) if a is not type(None)]
        if len(members) != 1:
            return None
        inner = _item_coercer(members[0], allow_control_chars)
        return None if inner is None else _optional_item_coercer(inner)
    if origin in _CONTAINER_ORIGINS:
        return _container_coercer(origin, get_args(item_type), allow_control_chars)
    return None


def _element_error(where: str, exc: ValueError) -> ValueError:
    return ValueError(f"{where}: {exc}")


def _nested_errors(
    prefix: str, exc: ValidationError | ValidationErrors
) -> ValidationErrors:
    """A nested model's refusal, each failing field keyed by its path under
    ``prefix``: ``inner.email`` for a model field, ``items.0.email`` for an
    element of a list, ``tags.k.email`` for a value of a mapping.

    The one shape a nested failure has, in every engine: the native
    constructor reports the same keys (``appendRaisedNested`` in
    ``zig/src/model_validator.zig``) and the request pre-validator names an
    element by the same dotted index, so the ``errors`` map of a refused body
    reads alike whichever layer refused it.
    """
    inner = exc.errors if isinstance(exc, ValidationErrors) else [exc]
    return ValidationErrors(
        [ValidationError(f"{prefix}.{e.field}", e.message) for e in inner]
    )


def _coerce_dict(
    coerce_key: Coerce | None, coerce_value: Coerce | None, value: Incoming
) -> Incoming:
    """A ``dict[K, V]`` value: every key and value read by its declared type.
    A frozendict is a mapping and is read into the dict the field declares."""
    if not isinstance(value, _MAPPINGS):
        raise ValueError(f"Expected dict, got {type(value).__name__}")
    if coerce_key is None and coerce_value is None:
        return value if isinstance(value, dict) else dict(value)
    return _read_mapping_items(coerce_key, coerce_value, value)


def _coerce_frozendict(
    coerce_key: Coerce | None, coerce_value: Coerce | None, value: Incoming
) -> Incoming:
    """A ``frozendict[K, V]`` value: the typed reader that restores a
    frozendict from its JSON form (an object, which arrives as a dict) or from
    a dict, every key and value read by its declared type as ``dict[K, V]``
    reads them. A frozendict whose items need no reading is itself."""
    if not isinstance(value, _MAPPINGS):
        raise ValueError(f"Expected frozendict, got {type(value).__name__}")
    if coerce_key is None and coerce_value is None:
        return value if isinstance(value, frozendict) else frozendict(value)
    return frozendict(_read_mapping_items(coerce_key, coerce_value, value))


def _read_mapping_items(
    coerce_key: Coerce | None,
    coerce_value: Coerce | None,
    value: dict[Incoming, Incoming] | frozendict[Incoming, Incoming],
) -> dict[Incoming, Incoming]:
    """A new dict of ``value``'s items, each key and value read by its coercer."""
    out: dict[Incoming, Incoming] = {}
    for key, item in value.items():
        read_key = key if coerce_key is None else coerce_key(key)
        if coerce_value is not None:
            try:
                item = coerce_value(item)
            except ValueError as exc:
                raise _element_error(f"Value at {key!r}", exc) from None
            except ValidationErrors as exc:
                raise _nested_errors(f"{key}", exc) from None
        out[read_key] = item
    return out


def _coerce_tuple_items(
    homogeneous: bool, readers: tuple[Coerce | None, ...], value: Incoming
) -> Incoming:
    """A ``tuple[...]`` value: each position read by its declared type."""
    if not isinstance(value, (tuple, list)):
        raise ValueError(f"Expected tuple, got {type(value).__name__}")
    if not readers:
        return tuple(value)
    if not homogeneous and len(value) != len(readers):
        raise ValueError(f"Expected {len(readers)} items, got {len(value)}")
    out: list[Incoming] = []
    for i, item in enumerate(value):
        reader = readers[0] if homogeneous else readers[i]
        if reader is not None:
            try:
                item = reader(item)
            except ValueError as exc:
                raise _element_error(f"Item {i}", exc) from None
            except ValidationErrors as exc:
                raise _nested_errors(f"{i}", exc) from None
        out.append(item)
    return tuple(out)


def _coerce_items(
    container: type, name: str, coerce_item: Coerce | None, value: Incoming
) -> Incoming:
    """A ``list``/``set``/``frozenset`` value: every element read by its
    declared type, and a new container built from what they were read as."""
    if container is list:
        if not isinstance(value, list):
            raise ValueError(f"Expected list, got {type(value).__name__}")
    elif not isinstance(value, _SET_SOURCES):
        raise ValueError(f"Expected {name}, got {type(value).__name__}")
    read: list[Incoming] = []
    if coerce_item is None:
        if container is list:
            return value
        read.extend(value)
    else:
        for i, item in enumerate(value):
            try:
                read.append(coerce_item(item))
            except ValueError as exc:
                raise _element_error(f"Item {i}", exc) from None
            except ValidationErrors as exc:
                raise _nested_errors(f"{i}", exc) from None
    if container is list:
        return read
    try:
        return container(read)
    except TypeError:
        raise ValueError(f"{name} items must be hashable") from None


def _container_coercer(
    container: type, args: tuple[Any, ...], allow_control_chars: bool
) -> Coerce:
    """The whole read of a ``container[args]`` value: the container checked,
    every element read by its declared type, and a new container built from
    what they were read as. A bare container (no args) is checked only."""
    if container is dict:
        coerce_key = key_coercer(args[0]) if args else None
        coerce_value = _item_coercer(args[1], allow_control_chars) if args else None
        return bind(_coerce_dict, coerce_key, coerce_value)

    if container is frozendict:
        coerce_key = key_coercer(args[0]) if args else None
        coerce_value = _item_coercer(args[1], allow_control_chars) if args else None
        return bind(_coerce_frozendict, coerce_key, coerce_value)

    if container is tuple:
        # `tuple[T, ...]` is homogeneous; `tuple[A, B]` states each position;
        # a bare `tuple` states nothing about its items.
        homogeneous = len(args) == 2 and args[1] is Ellipsis
        readers: tuple[Coerce | None, ...] = tuple(
            _item_coercer(a, allow_control_chars)
            for a in (args[:1] if homogeneous else args)
        )
        return bind(_coerce_tuple_items, homogeneous, readers)

    coerce_item = _item_coercer(args[0], allow_control_chars) if args else None
    return bind(_coerce_items, container, container.__name__, coerce_item)


def _field_container_coercer(
    check_type: type, type_args: tuple[Any, ...], allow_control_chars: bool
) -> Coerce | None:
    """The container coercer a field's validator reads its value through, or
    None when the field's existing path already reads it: a bare container, a
    list/set/frozenset of int, float, str, bool or models (the item loop and
    the native collection codes), a tuple whose items state nothing, a dict
    whose values state nothing (the key rule, if any, is ``dict_key_coercer``).
    """
    if not type_args:
        return None
    if check_type in (list, set, frozenset):
        item = type_args[0]
        if get_origin(item) is Annotated:
            # An element with its own constraints is read by them (the item
            # loop below this reader knows only the bare element types).
            if _extract_constraints(item)[1]:
                return _container_coercer(check_type, type_args, allow_control_chars)
            item = get_args(item)[0]
        if item in _LOOP_ITEM_TYPES or _is_basemodel_subclass(item):
            return None
        if get_origin(item) is Union:
            members = [a for a in get_args(item) if a is not type(None)]
            if members and all(_is_basemodel_subclass(a) for a in members):
                return None
        if _item_coercer(item, allow_control_chars) is None:
            return None
        return _container_coercer(check_type, type_args, allow_control_chars)
    if check_type is tuple:
        if len(type_args) == 2 and type_args[1] is Ellipsis:
            readers = (_item_coercer(type_args[0], allow_control_chars),)
        else:
            readers = tuple(_item_coercer(a, allow_control_chars) for a in type_args)
        if all(r is None for r in readers):
            return None
        return _container_coercer(tuple, type_args, allow_control_chars)
    if check_type is dict and len(type_args) == 2:
        if _item_coercer(type_args[1], allow_control_chars) is None:
            return None
        return _container_coercer(dict, type_args, allow_control_chars)
    if check_type is frozendict and len(type_args) == 2:
        # The key rule is part of this reader (there is no frozendict
        # counterpart of ``dict_key_coercer``); a frozendict whose keys and
        # values state nothing is read by its lax coercion, as a bare
        # ``frozendict`` is.
        if (
            key_coercer(type_args[0]) is None
            and _item_coercer(type_args[1], allow_control_chars) is None
        ):
            return None
        return _container_coercer(frozendict, type_args, allow_control_chars)
    return None


def _element_changes_on_read(item_type: Any) -> bool:
    """Whether an element declared as ``item_type`` is stored in a form that
    differs from the value it is read as: an enum member stored as its value,
    a Decimal/UUID/datetime/… stored as JSON text, a model stored as a mapping,
    a float stored as a JSON number, a tuple or set stored as an array —
    directly or anywhere inside a nested container. An int, str or bool
    element is stored as itself.

    A float is here because a JSON number is its text: ``1e20`` is stored as
    ``100000000000000000000`` and read back as the int it spells, so a
    ``list[float]`` read as it came out of the column would hold an int. The
    element's own coercer reads it back as the float."""
    if get_origin(item_type) is Annotated:
        item_type = get_args(item_type)[0]
    if isinstance(item_type, type):
        return (
            issubclass(item_type, enum.Enum)
            or item_type is bytes
            or item_type is float
            or item_type in _READ_BACK_AS_ANOTHER
            or item_type in LAX_COERCIONS
            or _is_basemodel_subclass(item_type)
        )
    origin = get_origin(item_type)
    if origin in _READ_BACK_AS_ANOTHER:
        return True
    if origin is Union or origin in _CONTAINER_ORIGINS:
        return any(
            _element_changes_on_read(a)
            for a in get_args(item_type)
            if a is not type(None) and a is not Ellipsis
        )
    return False


@dataclass(frozen=True, slots=True)
class StoredContainer:
    """How a container column whose elements are stored in their JSON form is
    written and read.

    ``read`` is the container coercer the field's validator reads through; the
    stored value goes through it on hydration. ``key_type`` is K for a
    ``dict[K, V]`` whose non-str keys are spelled as their JSON text on write
    (and read back by ``read``), None otherwise.
    """

    read: Coerce
    key_type: type | None


def stored_container(annotation: TypeForm[object]) -> StoredContainer | None:
    """The stored form of a container column, or None when it needs none.

    A row hydrated from the database bypasses the validators (its values were
    validated on write), so a JSONB ``dict[str, Status]`` or a
    ``list[Decimal]`` came back holding the JSON form of its elements — the
    strings — rather than the members and Decimals the field was written
    with; and the write refused the members outright, since a JSON column
    takes only JSON values. For a container annotation (optionally ``| None``)
    whose elements are stored in a different form than they are read as, the
    column is written as the JSON form ``model_dump_json`` gives it and read
    back through the field's own container coercer; for anything else this is
    None and the value is written and read as is.

    A tuple, set or frozenset is such a container whatever its elements are,
    and so is the bare ``tuple``/``set``/``frozenset``: a JSON column and an
    array column both hold a sequence, and both give it back as a list. A
    ``frozendict`` (bare or parameterised) is one too: a JSON column gives the
    object back as a dict.
    """
    reader = _stored_container_reader(annotation)
    if reader is None:
        return None
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    if get_origin(annotation) is Union:
        annotation = next(a for a in get_args(annotation) if a is not type(None))
    args = get_args(annotation)
    key_type = (
        args[0]
        if get_origin(annotation) in _MAPPINGS
        and args
        and key_coercer(args[0]) is not None
        else None
    )
    return StoredContainer(read=reader, key_type=key_type)


def stored_container_value(
    json_writers: dict[str, type | None], column: str, value: Any
) -> Any:
    """The value a model's container column is bound as.

    ``json_writers`` is the model's ``__dhi_container_writers__``: a column
    named there holds a JSON document and is bound as the JSON form
    (:func:`serialize_for_json`, its dict keys spelled under the key type the
    mapping names); any other container column the model translates is a
    PostgreSQL array, bound as the list the driver spells as an array, since
    a set has no array spelling of its own. ``None`` is NULL.

    Every writer of a row calls this — ``save()``, ``bulk_create``,
    ``bulk_update`` and the set-based ``update()`` — so a column holds one
    form whichever of them wrote it.

    A JSON string is bound as its JSON text. The driver hands a ``str`` to a
    JSON column verbatim, as the document's own text: ``done`` is then not
    JSON at all, and ``12`` or ``[1]`` would come back as a number or an
    array. A dict or list is serialized by the driver itself.

    Any other scalar — an int, a float, a bool — is bound as its JSON text
    too, written by the bind writer (``json_dumps_bind``). Handed to the
    driver bare, a float went as its numeric text, so ``0.0``, ``-0.0`` and
    ``2.0**53`` were stored as integers and read back as ``int``, and NaN or
    ±Infinity reached PostgreSQL as ``NaN``/``Infinity`` to be rejected as
    invalid JSON naming neither the column nor the value. The bind writer
    keeps a float's type and refuses a non-finite one; the refusal is raised
    here, naming the column, before any SQL is sent.
    """
    if value is None:
        return None
    if column in json_writers:
        form = serialize_for_json(value, json_writers[column])
        kind = type(form)
        if kind is str:
            return fast_json_dumps(form).decode("utf-8")
        if kind is dict or kind is list:
            return form
        try:
            return json_dumps_bind(form).decode("utf-8")
        except ValueError as exc:
            raise ValueError(f"column {column!r}: {exc}") from None
    return list(value)


def _stored_container_reader(annotation: TypeForm[object]) -> Coerce | None:
    """The coercer a stored container column is read back through, or None."""
    if get_origin(annotation) is Annotated:
        annotation = get_args(annotation)[0]
    optional = False
    if get_origin(annotation) is Union:
        members = [a for a in get_args(annotation) if a is not type(None)]
        if len(members) != 1:
            return None
        annotation = members[0]
        optional = True
    origin = get_origin(annotation)
    if origin is None and annotation in _READ_BACK_AS_ANOTHER:
        origin, args = annotation, ()
    elif origin in _CONTAINER_ORIGINS:
        args = get_args(annotation)
    else:
        return None
    if origin not in _READ_BACK_AS_ANOTHER and not any(
        _element_changes_on_read(a) for a in args if a is not Ellipsis
    ):
        return None
    reader = _container_coercer(origin, args, True)
    return _optional_item_coercer(reader) if optional else reader


# ── Per-field validators as pinned closures ─────────────────────────────────
#
# A field's validator is built once per class and called once per field per
# construction, from every thread. Built as a closure over the field name and
# its constraint row with ordinary cells, every call took a reference on each
# CELL — one shared object per variable (rule 4): the native field validator
# read 8 % of the machine's control at 24 threads. A pinned
# ``functools.partial`` read 98 % on 3.14, and 0.65x on 3.15, where calling a
# shared partial serialises its callers. ``immortal.bind`` builds a closure
# and pins its cells, which reads above the control on 3.15.


def _validate_native_field(
    field_name: str, native_constraints: tuple[Any, ...], value: Any
) -> Any:
    """One C call for type and bounds, its refusal named by field."""
    try:
        return _dhi_native.validate_field(value, field_name, native_constraints)
    except ValueError as e:
        raise ValidationError(field_name, str(e).removeprefix(field_name + ": "))


def _validate_native_field_custom(
    field_name: str,
    native_constraints: tuple[Any, ...],
    custom_validators: tuple[Any, ...],
    value: Any,
) -> Any:
    """Native type and bounds, then the field's custom validators in order."""
    value = _validate_native_field(field_name, native_constraints, value)
    for cv in custom_validators:
        # dynamic-attr: a custom validator is either a constraint object with
        # ``validate(value, field)`` or a plain callable, declared by the user
        value = cv.validate(value, field_name) if hasattr(cv, "validate") else cv(value)
    return value


def _validate_optional(inner: Callable[[Any], Any], value: Any) -> Any:
    """``None`` passes; anything else is the inner field's."""
    if value is None:
        return None
    return inner(value)


@dataclass(frozen=True, slots=True)
class _GeneralFieldSpec:
    """Everything the general field check reads, fixed when the field is built.

    The check was a closure over these values, and every call read each one
    through a cell every constructing thread shares — 6 % of the machine's
    control at 24 threads for one enum field, 30 % for the construction around
    it (rule 4). As fields of one pinned frozen instance they are slot reads on
    an immortal object, which parallelise.
    """

    allow_control_chars: bool
    allow_inf_nan: bool
    check_type: Any
    compiled_pattern: re.Pattern[str] | None
    container_coerce: Coerce | None
    custom_validators: tuple[Any, ...]
    decimal_places: int | None
    enum_type: type[enum.Enum] | None
    # The enum class's own value → member map (`_value2member_map_`), or None.
    enum_members: dict[Any, enum.Enum] | None
    field_name: str
    ge: Any
    gt: Any
    item_type: Any
    lax_coerce: Coerce | None
    le: Any
    lt: Any
    max_digits: int | None
    max_length: int | None
    min_length: int | None
    multiple_of: Any
    nested_model: type[BaseModel] | None
    optional_enum_type: type | None
    optional_model: type[BaseModel] | None
    pattern_str: str | None
    strict: bool
    strip_whitespace: bool
    to_lower: bool
    to_upper: bool
    unique_items: bool


def _validate_general(spec: _GeneralFieldSpec, value: Any) -> Any:
    """The general field check: what the native plan cannot express.

    It was a closure over these twenty-eight values; it reads them from its
    pinned spec instead (see ``_GeneralFieldSpec``).
    """
    # Enum coercion — fields annotated as Enum must hold enum instances,
    # not raw scalar values. Handles both `state: PostState` and
    # `state: PostState | None`. None passes through for optional.
    if spec.enum_type is not None:
        if value is None and spec.optional_enum_type is not None:
            return None
        # A member of exactly this class, then the class's value map — the
        # lookup `EnumType.__call__` itself makes first — and only then the
        # general forms. Both `isinstance` against an enum class and calling
        # one go through the enum metaclass and read 3-4 % of the machine's
        # control at 24 threads; the exact-type check and the pinned map read
        # scale. Aliases, `_missing_` and Flag's composite members still reach
        # the class call below, unchanged.
        coerced = None
        if type(value) is spec.enum_type:
            coerced = value
        elif spec.enum_members is not None:
            try:
                coerced = spec.enum_members.get(value)
            except TypeError:  # unhashable input: the class call names it
                coerced = None
        if coerced is None:
            if isinstance(value, spec.enum_type):
                coerced = value
            else:
                try:
                    coerced = spec.enum_type(value)
                except ValueError, TypeError:
                    raise ValidationError(
                        spec.field_name,
                        f"Invalid {spec.enum_type.__name__} value: {value!r}",
                    ) from None
        # Coercion is the whole of an enum field's type checking — no bound
        # or length below can be applied to a member — but a validator the
        # user attached to the annotation still has to run on the coerced
        # value, which is the only thing that can be done with it here.
        for custom_val in spec.custom_validators:
            if hasattr(custom_val, "validate"):
                coerced = custom_val.validate(coerced, spec.field_name)
            else:
                coerced = custom_val(coerced)
        return coerced

    # Type checking
    if spec.strict:
        if type(value) is not spec.check_type:
            raise ValidationError(
                spec.field_name,
                f"Expected exactly {spec.check_type.__name__}, got {type(value).__name__}",
            )
        # Strict names the container's own type; its elements are still
        # what the annotation says they are.
        if spec.container_coerce is not None:
            try:
                value = spec.container_coerce(value)
            except ValueError as exc:
                raise ValidationError(spec.field_name, str(exc)) from None
            except ValidationErrors as exc:
                raise _nested_errors(spec.field_name, exc) from None
    else:
        # Coerce compatible types
        if spec.lax_coerce is not None:
            try:
                value = spec.lax_coerce(value)
            except ValueError as exc:
                raise ValidationError(spec.field_name, str(exc)) from None
            except ValidationErrors as exc:
                raise _nested_errors(spec.field_name, exc) from None
        elif spec.check_type in (int, float) and not isinstance(value, spec.check_type):
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                # Reject fractional / non-finite floats for int fields instead
                # of silently truncating (int(1.5) -> 1). Whole-valued floats
                # such as 5.0 -> 5 are still accepted.
                if spec.check_type is int and (
                    not math.isfinite(value) or value != math.floor(value)
                ):
                    raise ValidationError(
                        spec.field_name,
                        f"Expected int, got float with fractional part: {value!r}",
                    )
                try:
                    value = spec.check_type(value)
                except ValueError, TypeError, OverflowError:
                    raise ValidationError(
                        spec.field_name,
                        f"Cannot convert {type(value).__name__} to {spec.check_type.__name__}",
                    )
            else:
                raise ValidationError(
                    spec.field_name,
                    f"Expected {spec.check_type.__name__}, got {type(value).__name__}",
                )
        elif spec.check_type is str and not isinstance(value, str):
            raise ValidationError(
                spec.field_name, f"Expected str, got {type(value).__name__}"
            )
        elif spec.check_type is bytes and not isinstance(value, bytes):
            # A str is its UTF-8 encoding: the text a bytes field's JSON
            # form holds, so a dumped model reads back as itself.
            try:
                value = coerce_bytes(value)
            except ValueError as exc:
                raise ValidationError(spec.field_name, str(exc)) from None
        elif spec.check_type is dict and not isinstance(value, dict):
            # A frozendict is a mapping: the field holds a dict of its items,
            # as the native dict check gives it. Strict refuses it above.
            if not isinstance(value, frozendict):
                raise ValidationError(
                    spec.field_name, f"Expected dict, got {type(value).__name__}"
                )
            value = dict(value)
        elif spec.check_type is bool and not isinstance(value, bool):
            raise ValidationError(
                spec.field_name, f"Expected bool, got {type(value).__name__}"
            )
        elif spec.check_type in (list, set, frozenset) and not isinstance(
            value, spec.check_type
        ):
            # A set's JSON form is an array, so a set or frozenset field
            # reads a list (or a tuple, or the other kind of set) as the
            # elements it holds; a list field reads only a list.
            if spec.check_type is list or not isinstance(value, _SET_SOURCES):
                raise ValidationError(
                    spec.field_name,
                    f"Expected {spec.check_type.__name__}, got {type(value).__name__}",
                )
            if spec.item_type is None:
                try:
                    value = spec.check_type(value)
                except TypeError:
                    raise ValidationError(
                        spec.field_name,
                        f"{spec.check_type.__name__} items must be hashable",
                    ) from None

    # String transformations (before validation)
    if isinstance(value, str):
        if spec.strip_whitespace:
            value = value.strip()
        if spec.to_lower:
            value = value.lower()
        if spec.to_upper:
            value = value.upper()
        if spec.check_type is str:
            refused = refused_text_message(value, spec.allow_control_chars)
            if refused is not None:
                raise ValidationError(spec.field_name, refused)

    # Numeric constraints
    if spec.gt is not None and value <= spec.gt:
        raise ValidationError(
            spec.field_name, f"Value must be > {spec.gt}, got {value}"
        )
    if spec.ge is not None and value < spec.ge:
        raise ValidationError(
            spec.field_name, f"Value must be >= {spec.ge}, got {value}"
        )
    if spec.lt is not None and value >= spec.lt:
        raise ValidationError(
            spec.field_name, f"Value must be < {spec.lt}, got {value}"
        )
    if spec.le is not None and value > spec.le:
        raise ValidationError(
            spec.field_name, f"Value must be <= {spec.le}, got {value}"
        )
    if spec.multiple_of is not None and value % spec.multiple_of != 0:
        raise ValidationError(
            spec.field_name,
            f"Value must be a multiple of {spec.multiple_of}, got {value}",
        )

    # Float-specific constraints
    if (
        not spec.allow_inf_nan
        and isinstance(value, float)
        and (math.isinf(value) or math.isnan(value))
    ):
        raise ValidationError(spec.field_name, f"Value must be finite, got {value}")

    # Length constraints (strings, bytes, collections)
    if spec.min_length is not None or spec.max_length is not None:
        length = len(value)
        if spec.min_length is not None and length < spec.min_length:
            raise ValidationError(
                spec.field_name, f"Length must be >= {spec.min_length}, got {length}"
            )
        if spec.max_length is not None and length > spec.max_length:
            raise ValidationError(
                spec.field_name, f"Length must be <= {spec.max_length}, got {length}"
            )

    # Pattern constraint
    if (
        spec.compiled_pattern is not None
        and isinstance(value, str)
        and not spec.compiled_pattern.fullmatch(value)
    ):
        raise ValidationError(
            spec.field_name, f"String does not match pattern '{spec.pattern_str}'"
        )

    # Decimal constraints
    if (spec.max_digits is not None or spec.decimal_places is not None) and isinstance(
        value, Decimal
    ):
        sign, digits, exp = value.as_tuple()
        num_digits = len(digits)
        if spec.max_digits is not None and num_digits > spec.max_digits:
            raise ValidationError(
                spec.field_name,
                f"Decimal must have at most {spec.max_digits} digits, got {num_digits}",
            )
        if spec.decimal_places is not None:
            actual_places = -exp if exp < 0 else 0
            if actual_places > spec.decimal_places:
                raise ValidationError(
                    spec.field_name,
                    f"Decimal must have at most {spec.decimal_places} decimal places, got {actual_places}",
                )

    # Unique items constraint
    if spec.unique_items and isinstance(value, list):
        seen = set()
        for item in value:
            item_key = repr(item)  # Use repr for unhashable items
            if item_key in seen:
                raise ValidationError(
                    spec.field_name,
                    f"List items must be unique, found duplicate: {item!r}",
                )
            seen.add(item_key)

    # List/set item type validation (e.g., List[int] validates each item is int)
    if spec.item_type is not None and isinstance(value, _SET_SOURCES):
        validated_items = []
        item_errors: list[ValidationError] = []
        for i, item in enumerate(value):
            # Check item type
            if spec.item_type is int:
                if not isinstance(item, int) or isinstance(item, bool):
                    raise ValidationError(
                        spec.field_name,
                        f"Item {i}: Expected int, got {type(item).__name__}",
                    )
            elif spec.item_type is float:
                if isinstance(item, bool):
                    raise ValidationError(
                        spec.field_name, f"Item {i}: Expected float, got bool"
                    )
                if not isinstance(item, (int, float)):
                    raise ValidationError(
                        spec.field_name,
                        f"Item {i}: Expected float, got {type(item).__name__}",
                    )
                item = float(item)  # Coerce int to float
            elif spec.item_type is str:
                if not isinstance(item, str):
                    raise ValidationError(
                        spec.field_name,
                        f"Item {i}: Expected str, got {type(item).__name__}",
                    )
                # An item is text in a text column (text[] or JSONB) and
                # is refused what a str field refuses: NUL fails the write,
                # the other C0 controls forge lines, a lone surrogate has
                # no encoding. The field's allow_control_chars reaches
                # its items.
                refused = refused_text_message(item, spec.allow_control_chars)
                if refused is not None:
                    raise ValidationError(spec.field_name, f"Item {i}: {refused}")
            elif spec.item_type is bool:
                if not isinstance(item, bool):
                    raise ValidationError(
                        spec.field_name,
                        f"Item {i}: Expected bool, got {type(item).__name__}",
                    )
            elif _is_basemodel_subclass(spec.item_type):
                # Every element is checked, and each refusal kept: a
                # mapping the model refuses by the dotted path of each
                # field it failed ("items.0.email"), anything else as the
                # element itself — what the native list check reports.
                if isinstance(item, _MAPPINGS):
                    try:
                        item = spec.item_type.model_validate(item)
                    except (ValidationError, ValidationErrors) as exc:
                        item_errors.extend(
                            _nested_errors(f"{spec.field_name}.{i}", exc).errors
                        )
                elif not isinstance(item, spec.item_type):
                    item_errors.append(
                        ValidationError(
                            spec.field_name,
                            f"Item {i}: Expected {spec.item_type.__name__} or dict, got {type(item).__name__}",
                        )
                    )
            validated_items.append(item)
        if item_errors:
            raise ValidationErrors(item_errors)
        # Reconstruct the collection as the declared container, which is
        # what a set field read from a JSON array becomes.
        if spec.check_type is list:
            value = validated_items
        else:
            try:
                value = spec.check_type(validated_items)
            except TypeError:
                raise ValidationError(
                    spec.field_name,
                    f"{spec.check_type.__name__} items must be hashable",
                ) from None

    # Optional[Model] validation - convert dict to model
    if spec.optional_model is not None and value is not None:
        if isinstance(value, spec.optional_model):
            pass  # Already validated
        elif isinstance(value, _MAPPINGS):
            try:
                value = spec.optional_model.model_validate(value)
            except (ValidationError, ValidationErrors) as exc:
                raise _nested_errors(spec.field_name, exc) from None
        else:
            raise ValidationError(
                spec.field_name,
                f"Expected {spec.optional_model.__name__}, dict, or None, got {type(value).__name__}",
            )

    # Nested BaseModel validation
    if spec.nested_model is not None:
        if isinstance(value, spec.nested_model):
            pass  # Already validated
        elif isinstance(value, _MAPPINGS):
            try:
                value = spec.nested_model.model_validate(value)
            except (ValidationError, ValidationErrors) as exc:
                raise _nested_errors(spec.field_name, exc) from None
        else:
            raise ValidationError(
                spec.field_name,
                f"Expected {spec.nested_model.__name__} or dict, got {type(value).__name__}",
            )

    # Custom validators (objects with .validate() or callables)
    for custom_val in spec.custom_validators:
        if hasattr(custom_val, "validate"):
            value = custom_val.validate(value, spec.field_name)
        else:
            value = custom_val(value)

    return value


def _build_validator(
    field_name: str,
    base_type: type,
    constraints: list[Any],
    config: ConfigDict | None = None,
) -> Any:
    """Build a compiled validator function for a field.

    Returns a function that takes a value and returns the validated/transformed value,
    or raises ValidationError.

    Supports nested BaseModel validation.
    """
    # An Annotated that reaches here still wrapped has to be unwrapped before
    # anything reads it. The Optional branch below recurses with the union's
    # single non-None member passed through verbatim, so `Annotated[str, f] |
    # None` arrives here as `base_type = Annotated[str, f]` — and every read
    # below would then see `check_type = typing.Annotated`, which matches no
    # branch of the type-check chain and carries none of the metadata. The
    # field would validate as if the annotation said nothing at all: no type
    # check, no bound, no length, and a callable validator written inside the
    # Annotated silently never called. Metadata closest to the type comes
    # first, matching how _extract_constraints orders a nested Annotated.
    if get_origin(base_type) is Annotated:
        base_type, inner_constraints = _extract_constraints(base_type)
        constraints = inner_constraints + list(constraints)
    # A Literal states the values the field may hold: a membership check the
    # field runs with its other custom checks.
    if get_origin(base_type) is Literal:
        values = get_args(base_type)
        constraints = [*constraints, _LiteralCheck(values, _literal_text(values))]

    # Collect all constraints from both individual metadata and FieldInfo objects
    folded = fold_constraints(constraints, config)
    gt = folded.gt
    ge = folded.ge
    lt = folded.lt
    le = folded.le
    multiple_of = folded.multiple_of
    min_length = folded.min_length
    max_length = folded.max_length
    pattern_str = folded.pattern_str
    strict = folded.strict
    strip_whitespace = folded.strip_whitespace
    to_lower = folded.to_lower
    to_upper = folded.to_upper
    allow_inf_nan = folded.allow_inf_nan
    max_digits = folded.max_digits
    decimal_places = folded.decimal_places
    unique_items = folded.unique_items
    allow_control_chars = folded.allow_control_chars
    custom_validators = folded.custom_validators

    # Check if base_type is a nested BaseModel
    nested_model = None
    if _is_basemodel_subclass(base_type):
        nested_model = base_type

    # Pre-compile pattern if present
    compiled_pattern = re.compile(pattern_str) if pattern_str else None

    # Determine the expected Python type for type checking
    # Handle generic types (List[int] -> list, Set[str] -> set, etc.)
    check_type = base_type
    type_origin = get_origin(base_type)
    type_args = get_args(base_type) if type_origin is not None else ()
    if type_origin is not None:
        check_type = type_origin

    # Extract item type for collection validation (List[int] -> int, etc.)
    item_type = None
    if type_origin in (list, set, frozenset) and type_args:
        item_type = type_args[0]

    # Handle Optional[T] = Union[T, None] - extract T if it's a BaseModel
    optional_model = None
    if type_origin is Union:
        non_none_args = [a for a in type_args if a is not type(None)]
        if len(non_none_args) == 1:
            inner_type = non_none_args[0]
            if _is_basemodel_subclass(inner_type):
                optional_model = inner_type

    # Detect enum types at closure-build time. Fields annotated as an
    # enum subclass should coerce raw scalar values (str from text
    # columns, int from IntEnum columns) into enum instances on read
    # or assignment, so equality checks like `post.state ==
    # PostState.ACTIVE` compare enum instances rather than raw
    # strings/ints.
    is_enum_type = isinstance(check_type, type) and issubclass(check_type, enum.Enum)
    # Same detection for Optional[Enum] — coerce the non-None branch
    optional_enum_type: type | None = None
    if type_origin is Union:
        for _arg in type_args:
            if (
                _arg is not type(None)
                and isinstance(_arg, type)
                and issubclass(_arg, enum.Enum)
            ):
                optional_enum_type = _arg
                break
    # The one enum class this field coerces to, whichever form declared it.
    enum_type: type[enum.Enum] | None = (
        check_type if is_enum_type else optional_enum_type
    )

    # The lax coercion for a typed scalar — Decimal, datetime, date, time,
    # timedelta, UUID, the ipaddress types, tuple — and for a `dict[K, V]` whose
    # keys come back from JSON text as strings. Without it the type check below
    # had no arm for these types and a field accepted anything at all. A custom
    # field attached to the annotation is that field's own statement of what it
    # accepts (a DurationField takes "1 day 02:00:00", a MoneyField any number),
    # so it keeps that authority and no built-in coercion runs ahead of it.
    #
    # A container whose elements have such a rule — `list[Status]`,
    # `dict[str, Decimal]`, `tuple[UUID, ...]` — is read through its container
    # coercer, which gives every element the rule its type has as a field;
    # `item_type` is cleared so the item loop below does not read it twice.
    lax: LaxCoercion | None = None
    container_coerce: Coerce | None = None
    spelled_key_type: Any = None
    if not is_enum_type and not any(
        isinstance(cv, _CustomFieldCheck) for cv in custom_validators
    ):
        if check_type in _CONTAINER_ORIGINS:
            container_coerce = _field_container_coercer(
                check_type, type_args, allow_control_chars
            )
        if container_coerce is not None:
            lax = LaxCoercion(None, container_coerce)
            item_type = None
        elif check_type is dict:
            key_coerce = dict_key_coercer(type_args[0]) if type_args else None
            if key_coerce is not None:
                lax = LaxCoercion(None, key_coerce)
        elif isinstance(check_type, type):
            lax = LAX_COERCIONS.get(check_type)
        if (
            check_type in _MAPPINGS
            and type_args
            and not strict
            and key_coercer(type_args[0]) is not None
        ):
            spelled_key_type = type_args[0]
            if lax is not None:
                lax = LaxCoercion(lax.exact, lax.coerce, spells_keys=True)
    lax_coerce: Coerce | None = lax.coerce if lax is not None else None

    # Optional[scalar/collection] = Union[T, None] with a single non-None member:
    # validate the inner type via a recursively-built validator and let None pass
    # through. We return early — BEFORE the native-constraints path below — on
    # purpose: routing the inner type's check_type straight into the native path
    # would compile the field as non-nullable and wrongly reject None. Optional
    # of a BaseModel/Enum is handled above (optional_model / optional_enum_type);
    # multi-member unions keep pass-through behavior.
    if type_origin is Union and optional_model is None and optional_enum_type is None:
        _non_none = [a for a in type_args if a is not type(None)]
        if len(_non_none) == 1:
            _inner_validator = _build_validator(
                field_name, _non_none[0], constraints, config
            )

            optional_validator = bind(_validate_optional, _inner_validator)

            # dynamic-attr: whether the recursively built inner validator
            # compiled natively is exactly the question, and the tag is the only
            # record of it — there is no typed carrier for a closure's origin
            _inner_plan = getattr(_inner_validator, "__dhi_native_plan__", None)
            if _inner_plan is not None:
                # Everything the inner field compiled, plus the nullable flag the
                # native validator reads to let None through untouched. Optional
                # used to be the end of the road for native compilation, and
                # since `created_at: datetime | None` is on every model, that one
                # gap is what kept every ORM class off the ultra-fast path.
                optional_validator.__dhi_native_plan__ = _inner_plan.as_nullable()
            # dynamic-attr: the same closure tag as the plan above — the key
            # type the inner field reads a dict's keys back as, or None
            optional_validator.__dhi_spelled_key_type__ = getattr(
                _inner_validator, "__dhi_spelled_key_type__", None
            )
            return optional_validator

    general_spec = _GeneralFieldSpec(
        allow_control_chars=allow_control_chars,
        allow_inf_nan=allow_inf_nan,
        check_type=check_type,
        compiled_pattern=compiled_pattern,
        container_coerce=container_coerce,
        custom_validators=tuple(custom_validators),
        decimal_places=decimal_places,
        enum_type=enum_type,
        enum_members=(enum_type._value2member_map_ if enum_type is not None else None),
        field_name=field_name,
        ge=ge,
        gt=gt,
        item_type=item_type,
        lax_coerce=lax_coerce,
        le=le,
        lt=lt,
        max_digits=max_digits,
        max_length=max_length,
        min_length=min_length,
        multiple_of=multiple_of,
        nested_model=nested_model,
        optional_enum_type=optional_enum_type,
        optional_model=optional_model,
        pattern_str=pattern_str,
        strict=strict,
        strip_whitespace=strip_whitespace,
        to_lower=to_lower,
        to_upper=to_upper,
        unique_items=unique_items,
    )
    # The spec lives as long as the class that owns the field; pinned whole —
    # the instance and every value its fields hold — before any thread reads it.
    pin_frozen_value(general_spec)
    validator = bind(_validate_general, general_spec)

    # A `dict[K, V]` field whose reader turns each key's JSON text back into a
    # K (the lax key coercion, which strict turns off) is the one place a
    # model's JSON form may spell a non-str key as its text. The tag is K —
    # the writer needs it to spell an enum key as its member's value and to
    # refuse an IntEnum key under `dict[int, V]` — or None. The class reads
    # it once, into `__dhi_spelled_key_fields__`.
    validator.__dhi_spelled_key_type__ = spelled_key_type

    # --- NATIVE ACCELERATION PATH ---
    # Use C extension for type check + numeric bounds + string length in one call.
    # Falls back to Python for: regex patterns, decimal constraints, unique items, nested models.
    native_type_code = _TYPE_CODES.get(check_type)
    if (
        native_type_code is None
        and check_type is dict
        # A dict whose keys must be read back through a key coercer is a
        # coerced field (below), not a plain dict check.
        and lax is None
        # Every remaining constraint would be applied by the native validator
        # to a value it cannot compare or measure — `gt` or `max_length`
        # against a dict — so the field only qualifies when none of them is
        # declared. The JSONB columns that motivate this declare none.
        and gt is None
        and ge is None
        and lt is None
        and le is None
        and multiple_of is None
        and min_length is None
        and max_length is None
    ):
        native_type_code = _NATIVE_DICT_TYPE_CODE

    can_use_native = (
        compiled_pattern is None
        and max_digits is None
        and decimal_places is None
        and not unique_items
        and nested_model is None
        and native_type_code is not None
    )

    if can_use_native:
        native_constraints = (
            native_type_code,
            int(strict),
            gt,
            ge,
            lt,
            le,
            multiple_of,
            min_length,
            max_length,
            int(allow_inf_nan),
            0,  # format_code=0 (handled by custom validators)
            int(strip_whitespace),
            int(to_lower),
            int(to_upper),
            0,  # nullable — the Optional wrapper above flips this slot
            int(allow_control_chars),
        )

        if custom_validators:
            # Native for type+bounds, then Python for custom validators
            return bind(
                _validate_native_field_custom,
                field_name,
                native_constraints,
                tuple(custom_validators),
            )
        else:
            # Fully native - one C call handles everything
            native_validator = bind(
                _validate_native_field, field_name, native_constraints
            )
            # Tag for batch init_model detection
            native_validator.__dhi_native_plan__ = NativeFieldPlan(native_constraints)
            return native_validator

    # An enum field keeps the Python closure as its per-field validator — the
    # standalone native validate_field takes only a row of numbers, with no
    # place for the class it would have to call to coerce. The class-level
    # spec is a different protocol: it carries a type object, so the field is
    # still natively eligible and its class can still reach the fast path.
    # Seven of the twenty model classes in the bundled news service were held
    # off it by exactly this, after timestamps stopped holding the rest off.
    if enum_type is not None and not custom_validators:
        plan = _enum_plan(enum_type)
        validator.__dhi_native_plan__ = (
            plan.as_nullable() if optional_enum_type is not None else plan
        )
        return validator

    # A coerced field is described the same way: the per-field validator is the
    # Python closure (`validate_field` has no slot for the coercer), and the
    # class-level spec carries `(exact class, coercer)` so the class stays on
    # the ultra-fast path. Only when coercion is the whole of the check — a
    # strict field asks for an exact type and no coercion, and a bound, length,
    # pattern, decimal limit or custom validator is applied by the Python
    # closure after coercing — does the native form reproduce it exactly.
    if (
        lax is not None
        and not strict
        and not custom_validators
        and not unique_items
        and compiled_pattern is None
        and max_digits is None
        and decimal_places is None
        and gt is None
        and ge is None
        and lt is None
        and le is None
        and multiple_of is None
        and min_length is None
        and max_length is None
    ):
        validator.__dhi_native_plan__ = _coerced_plan(lax)
        return validator

    # A homogeneous collection field is eligible the same way an enum one is:
    # the standalone `validate_field` takes only a row of numbers and so has no
    # place for the container class, but the class-level spec carries a type
    # object, so the field can still be described natively and its class can
    # still reach the ultra-fast path. Before this, item validation was a Python
    # loop with no native description at all, so ONE `tags: list[str]` demoted
    # its entire class — the same all-or-nothing rule timestamps, enums and
    # per-instance defaults used to trip.
    #
    # The conditions are the ones under which the native checker reproduces the
    # Python loop exactly. A numeric bound would be applied by the Python
    # validator to a whole collection (`value <= gt` against a list, which does
    # not compare) and skipped by the native one, so a field declaring one keeps
    # the Python closure rather than quietly changing meaning. `strict` asks for
    # an exact-type check the native side has no type object to make. The
    # remaining blockers — a pattern, decimal bounds, `unique_items`, a custom
    # validator — are the same ones that keep a scalar field off the native path.
    container = _NATIVE_COLLECTION_KINDS.get(check_type)
    if (
        container is not None
        # A collection whose elements a coercer reads (`list[Decimal]`, an
        # element with its own constraints) has cleared `item_type` above:
        # this plan would take it for a bare list and read no element.
        and container_coerce is None
        and not strict
        and not custom_validators
        and not unique_items
        and compiled_pattern is None
        and max_digits is None
        and decimal_places is None
        and gt is None
        and ge is None
        and lt is None
        and le is None
        and multiple_of is None
    ):
        # No type argument means a bare `list` / `set` / `frozenset`: the
        # container is checked and the items are not, which is what the Python
        # validator does for the same annotation.
        # Only a bare class can be one of the four native element types; any
        # other annotation (a generic, an Annotated whose metadata need not
        # hash) is not a key of the table.
        if item_type is None:
            item_code = 0
        elif isinstance(item_type, type):
            item_code = _NATIVE_COLLECTION_ITEM_CODES.get(item_type, -1)
        else:
            item_code = -1
        if item_code >= 0:
            validator.__dhi_native_plan__ = _collection_plan(
                container, item_code, min_length, max_length
            )

    return validator


@dataclass(frozen=True, slots=True)
class ResolvedHints:
    """The annotations that resolved, and the fields whose annotation did not.

    A field in `unresolved` contributes nothing: no entry in `__dhi_fields__`,
    no validator, no place in `model_fields`. That is why the caller has to act
    on it rather than log it.
    """

    hints: dict[str, type]
    unresolved: tuple[str, ...]


class UnresolvedAnnotationError(NameError):
    """A field annotation still names a type that does not exist.

    Raised on first construction (and on schema generation) rather than at class
    creation, because the name is very often defined further down the same
    module — two classes that reference each other are the normal case, and they
    resolve on their own. This is what is left once that has been tried.
    """


# Classes whose annotations named something not yet defined. Creating any model
# class retries them, which is what makes a reference to a class defined LOWER
# in the module work as written: the class that completes the cycle is itself a
# model, so its creation is the event that resolves the one waiting on it.
_PENDING_RESOLUTION: list[type] = []


def _resolve_hints(cls, extra_ns: dict[str, type] | None = None) -> ResolvedHints:
    """Resolve type hints for a class, handling forward references.

    Passes the module's global namespace and includes the class itself
    in localns so self-referencing models work. `extra_ns` carries a class that
    has been built but whose name its module has not bound yet — the class
    statement binds the name only after the metaclass returns, so a retry
    triggered from inside that metaclass call must be handed it directly.
    """
    # Build namespace: module globals + the class itself for self-references
    module = sys.modules.get(cls.__module__, None)
    globalns = module.__dict__ if module else {}
    localns = {cls.__name__: cls}
    if extra_ns:
        localns.update(extra_ns)

    try:
        hints = get_type_hints(
            cls, globalns=globalns, localns=localns, include_extras=True
        )
    # blind-except: get_type_hints evaluates eagerly and raises on the first unresolvable name; fall back to the forward-ref-tolerant resolution below so one bad annotation can't disable validation for the whole model.
    except Exception:
        # get_type_hints evaluates eagerly and raises on the first unresolvable
        # name. Fall back to a forward-ref-tolerant resolution (PEP 649 /
        # annotationlib) so one bad annotation can't disable validation for the
        # whole model.
        hints = {}
        for klass in reversed(cls.__mro__):
            if klass is object:
                continue
            try:
                hints.update(
                    annotationlib.get_annotations(
                        klass, format=annotationlib.Format.FORWARDREF
                    )
                )
            # blind-except: skip an MRO class whose annotations can't be read at all; the remaining base classes still contribute their resolvable hints.
            except Exception:
                continue

    # An annotation that did not resolve to a real type — a ForwardRef or a bare
    # string for a name not yet defined — is reported back rather than becoming
    # a broken required field. The caller retries it when more names exist and
    # refuses to construct the class while any remain.
    resolved: dict[str, type] = {}
    unresolved: list[str] = []
    for field_name, hint in hints.items():
        # A ClassVar is not a field, so it is neither resolved into one nor
        # reported as one waiting on a name. Left as text — which is what a
        # module using future annotations leaves — it would otherwise refuse to
        # construct the class over an annotation that contributes nothing.
        if is_classvar_annotation(hint):
            continue
        if isinstance(hint, (str, annotationlib.ForwardRef)):
            unresolved.append(field_name)
        else:
            resolved[field_name] = hint
    return ResolvedHints(hints=resolved, unresolved=tuple(sorted(set(unresolved))))


def _recompile_resolved(cls, resolution: ResolvedHints) -> None:
    """Install a fresh resolution on a class and re-pick its `__init__`."""
    _compile_model_fields(cls, resolution.hints)
    cls.__dhi_unresolved_fields__ = resolution.unresolved
    _install_managed_init(cls)


def _retry_pending_resolution(extra_ns: dict[str, type]) -> None:
    """Re-resolve every class still waiting on a name, keeping those that fail."""
    still_pending: list[type] = []
    for cls in _PENDING_RESOLUTION:
        resolution = _resolve_hints(cls, extra_ns)
        if resolution.unresolved:
            still_pending.append(cls)
            continue
        _recompile_resolved(cls, resolution)
    _PENDING_RESOLUTION[:] = still_pending


def _resolve_now_or_raise(cls) -> None:
    """Last chance before a class is used: resolve, or say exactly what is missing.

    Re-reads the module namespace, which may have gained the name since the
    class was created (a later import, a class defined after every model in the
    module). Only a name that is still nowhere reaches the raise.
    """
    resolution = _resolve_hints(cls)
    if not resolution.unresolved:
        _recompile_resolved(cls, resolution)
        if cls in _PENDING_RESOLUTION:
            _PENDING_RESOLUTION.remove(cls)
        return
    names = ", ".join(repr(f) for f in resolution.unresolved)
    raise UnresolvedAnnotationError(
        f"{cls.__name__}: the annotation for {names} names a type that is not "
        f"defined, so the field has no validator and would be dropped silently. "
        f"Classes that reference each other resolve on their own once both "
        f"exist; this one does not, so the name is misspelled or lives "
        f"somewhere {cls.__module__} cannot see. Define it, or call "
        f"{cls.__name__}.model_rebuild() once it exists."
    )


@dataclass(frozen=True, slots=True, init=False)
class AttrWriteGuard:
    """What an assignment to ONE name owes before the value is stored.

    A name has a guard only when something is actually owed: the field is
    frozen, or the class asked for validate-on-assignment. Every other name —
    which on a class that asks for neither is every name there is — has no
    entry, and the write never looks one up.
    """

    frozen: bool
    validator: Callable[[Any], Any] | None
    track_fields_set: bool

    def __init__(
        self,
        frozen: bool,
        validator: Callable[[Any], Any] | None,
        track_fields_set: bool,
    ) -> None:
        # A frozen dataclass cannot assign to itself, and the generated
        # constructor reaches `object.__setattr__` through a closure cell once
        # per field. One of these is built per guarded name per class, so the
        # constructor is written out instead.
        object_setattr(self, "frozen", frozen)
        object_setattr(self, "validator", validator)
        object_setattr(self, "track_fields_set", track_fields_set)


@dataclass(frozen=True, slots=True, init=False)
class AttrWritePlan:
    """Everything the assignment guard needs, decided at class creation.

    ``BaseModel.__setattr__`` used to re-derive this per write: it read
    ``cls.model_config``, called ``get_config_value`` twice, tested the name
    against ``cls.model_fields``, indexed that dict, and read ``frozen`` off
    the ``FieldInfo`` that came back — six reads of tables every thread in the
    process shares, to answer a question that cannot change after the class
    statement finishes. The answer is computed once and held here instead.

    ``unguarded`` is the one field the fast decision reads, and on a class that
    is neither frozen nor validate-on-assignment and declares no frozen field
    it is True — which is what lets that class hand assignment back to the
    interpreter entirely. See :func:`_install_attr_write_route`.
    """

    unguarded: bool
    model_frozen: bool
    model_name: str
    guards: dict[str, AttrWriteGuard]

    def __init__(
        self,
        unguarded: bool,
        model_frozen: bool,
        model_name: str,
        guards: dict[str, AttrWriteGuard],
    ) -> None:
        object_setattr(self, "unguarded", unguarded)
        object_setattr(self, "model_frozen", model_frozen)
        object_setattr(self, "model_name", model_name)
        object_setattr(self, "guards", guards)


#: The plan every class gets that guards nothing. One object, shared: a plan
#: holds no per-class state beyond the name it reports in a frozen model's
#: error message, and an unguarded plan never reports one.
_UNGUARDED_PLAN: AttrWritePlan = immortal(
    AttrWritePlan(
        unguarded=True, model_frozen=False, model_name="", guards=immortal({})
    )
)

#: ``BaseModel``'s own guarding writers, bound after the class body runs.
#: A subclass whose inherited writer is one of these — or the plain
#: ``object`` one this module installs in their place — is one this module
#: decided and may decide again; anything else is a writer a user wrote, and
#: is left exactly where it is.
_GUARDED_SETATTR: Callable[..., None] | None = None
_GUARDED_DELATTR: Callable[..., None] | None = None


def _build_attr_write_plan(cls) -> None:
    """Decide, once, what an assignment onto ``cls`` owes, and pin the answer.

    Called at the end of every field compilation — class creation and every
    ``model_rebuild`` — because the config and the field table it reads are
    exactly what that compilation produces.

    The set this pins is bounded by the program text: one plan, one guard per
    guarded field name, per compilation of a class, and a class is compiled
    when its class statement runs plus once more for each explicit
    ``model_rebuild``. The tables pinned alongside it — ``model_config``,
    ``model_fields`` and the ``FieldInfo`` objects it holds, and the compiled
    validators — are built by the same compilation and replaced by nothing
    afterwards, so they live exactly as long as the class does.
    """
    config = cls.model_config
    if config is not None:
        immortal(config)
        immortalize_values(config)
    model_fields = cls.model_fields
    immortal(model_fields)
    immortalize_values(model_fields)
    validators = cls.__dhi_validators__
    immortal(validators)
    immortalize_values(validators)

    model_frozen = bool(get_config_value(config, "frozen", False))
    validate_assignment = bool(get_config_value(config, "validate_assignment", False))
    guards: dict[str, AttrWriteGuard] = {}
    for field_name, field_info in model_fields.items():
        field_frozen = bool(field_info.frozen)
        if not field_frozen and not validate_assignment:
            continue
        guards[immortal(sys.intern(field_name))] = immortal(
            AttrWriteGuard(
                frozen=field_frozen,
                validator=validators.get(field_name) if validate_assignment else None,
                track_fields_set=validate_assignment,
            )
        )

    if model_frozen or guards:
        plan = immortal(
            AttrWritePlan(
                unguarded=False,
                model_frozen=model_frozen,
                model_name=cls.__name__,
                guards=immortal(guards),
            )
        )
    else:
        plan = _UNGUARDED_PLAN
    cls.__dhi_attr_write_plan__ = plan
    _install_attr_write_route(cls, plan)
    # Read back from the class rather than inferred from the plan: the route
    # is installed only over a writer this module owns, so a class carrying a
    # writer a user wrote keeps it however unguarded its plan says it is. The
    # one question a caller that wants to store WITHOUT entering any override
    # has to answer is whether there is an override to enter, and that is what
    # this says. The ORM's hydration constructors read it once per row.
    cls.__dhi_store_is_objects__ = cls.__setattr__ is object.__setattr__
    # Whether this class refuses EVERY assignment, which is a different
    # question from whether it has an override to enter. A class that asked
    # for validate-on-assignment has an override and still wants a write to go
    # through it, so a value written back onto a field is validated the way any
    # other value is. A FROZEN class refuses all of them — and the framework's
    # own bookkeeping, a hydration flag or the primary key the database just
    # generated, is not an assignment a caller made and must not be refused.
    # Those writes read this rather than the flag above; see
    # `hyperdjango.models.owned_store`.
    cls.__dhi_model_frozen__ = model_frozen


def owned_store(model_cls: type) -> Callable[..., None]:
    """The route the FRAMEWORK writes its OWN values through on ``model_cls``.

    A row is not only what a caller put in it. The database generates the
    primary key, ``RETURNING`` hands back every column left to a DB-side
    default, ``refresh_from_db`` re-reads the row, ``TimestampMixin`` owns two
    columns outright, and hydration marks the instance as loaded. None of
    those is an assignment a caller made, and a model that declares
    ``model_config = {"frozen": True}`` is refusing the CALLER's assignments,
    not the database's answers — so on such a class the framework stores
    around the guard, exactly as the three hydration constructors already do
    when they hand over a row's mapping.

    Every other class gets ``setattr``: on a class that guards nothing that is
    the interpreter's own generic setter, and on a class that asked for
    validate-on-assignment it is that class's override, which such a class
    DOES want entered — a value written back onto a field should be validated
    the way any other value is. Only ``frozen`` refuses something the
    framework must not be refused, so only ``frozen`` changes the route.

    Resolved once per operation rather than once per write: the answer is a
    fact about the class, settled when its class statement ran.
    """
    return object_setattr if model_cls.__dhi_model_frozen__ else setattr


def validate_write(
    model_cls: type[BaseModel], values: Mapping[str, Any]
) -> dict[str, Any]:
    """The values a write may put in the row, each through its field's validator.

    The ONE check every writer runs before a value reaches storage — ``save()``
    for the columns it writes, ``QuerySet.update()`` for the literal values it
    sets, ``bulk_create``/``bulk_update``, ``loaddata``, the admin's writers.
    The validator applied is the compiled per-field validator the model's
    constructor already uses (``__dhi_validators__``: the native
    ``validate_field`` call for a native-eligible field, the Python closure
    otherwise), so a constraint declared once on ``Field(...)`` means the same
    thing at construction and at every write. Before this, validation ran only
    in ``__init__``: a value assigned afterwards, handed to ``update()``, or
    loaded from a fixture reached the database unchecked.

    Returns the values as the validators left them — coerced and transformed
    (a stripped string, an enum member for a raw value) — keyed as given. A
    name the model has no validator for (the discriminator of a single-table
    hierarchy) passes through untouched, and so does ``None``: whether a
    column may be NULL is the column's own NOT NULL, derived from the same
    annotation. Every failing field is reported, not just the first, as one
    :class:`ValidationErrors` — which the response boundary answers with a 400
    carrying the ``errors`` map.
    """
    validators = model_cls.__dhi_validators__
    checked: dict[str, Any] = {}
    errors: list[ValidationError] = []
    for name, value in values.items():
        validator = validators.get(name)
        if validator is None or value is None:
            checked[name] = value
            continue
        try:
            checked[name] = validator(value)
        except ValidationError as exc:
            errors.append(exc)
        except ValidationErrors as exc:
            # A nested model's own failures, already named by their path
            # under this field (``_nested_errors``).
            errors.extend(exc.errors)
    if errors:
        raise ValidationErrors(errors)
    return checked


def field_has_default(model_cls: type[BaseModel], name: str) -> bool:
    """Whether field ``name`` declares a default, so input may omit it.

    Read from the class's compiled field table, which holds every field the
    class has — one a mixin or an abstract parent declared as well as one its
    own body wrote — and from the field's declaration itself: a bare
    ``Field()`` carrying only database metadata declares no default, even
    though the constructor stays lenient about it.
    """
    field = model_cls.__dhi_fields__.get(name)
    if field is None:
        return False
    info = field["field_info"]
    return info.default is not _MISSING or info.default_factory is not None


def _writer_is_ours(writer: object) -> bool:
    """Whether ``writer`` is one this module installed, rather than a user's."""
    return (
        writer is _GUARDED_SETATTR
        or writer is _GUARDED_DELATTR
        or writer is object.__setattr__
        or writer is object.__delattr__
    )


def _install_attr_write_route(cls, plan: AttrWritePlan) -> None:
    """Point ``cls`` at the cheapest assignment route its configuration allows.

    A class that guards nothing wants no override at all, and saying so is
    what this does: ``__setattr__`` is handed back to ``object``. Assigning
    ``object.__setattr__`` into a class body is not the same thing as CALLING
    it — the interpreter resolves the wrapper descriptor back to the slot
    function it wraps, so the class's ``tp_setattro`` becomes
    ``PyObject_GenericSetAttr`` itself and a plain ``instance.field = value``
    reaches it with no Python frame and no descriptor call in between.

    That distinction is the whole of this path's cost at width.
    ``scripts/bench_model_attr_write_bisect.py`` measures the same store four
    ways across twenty-four threads: written as ``instance.field = value`` on a
    class that overrides nothing it runs at 127 M/s and 5.1x, on a class that
    hands ``__setattr__`` back to ``object`` at 125 M/s and 6.5x — and CALLED
    as ``object.__setattr__(instance, name, value)``, which is what the
    override did at the end of every write, at 4.4–11 M/s and 0.5–4.0x. The
    class, its MRO, the config, the field table and the ``FieldInfo`` under the
    name being stored are all pinned and none of that moves the called shape:
    it is the wrapper-descriptor call itself, and the only way past it is not
    to make one.

    A class that DOES guard something keeps the override, which now reads the
    plan this installs rather than re-deriving it, and pays the call.

    A user's own ``__setattr__`` is never displaced: only a writer this module
    installed is replaced by another one.
    """
    if _GUARDED_SETATTR is None:
        # BaseModel's own creation, before its writers exist to install.
        return
    if _writer_is_ours(cls.__setattr__):
        wanted = object.__setattr__ if plan.unguarded else _GUARDED_SETATTR
        if cls.__dict__.get("__setattr__") is not wanted:
            cls.__setattr__ = wanted
    if _writer_is_ours(cls.__delattr__):
        # Deletion is refused only by a frozen MODEL; a frozen field is about
        # assignment and says nothing about `del`, which is the rule the
        # override had and the one kept here.
        wanted_del = object.__delattr__ if not plan.model_frozen else _GUARDED_DELATTR
        if cls.__dict__.get("__delattr__") is not wanted_del:
            cls.__delattr__ = wanted_del


def _compile_model_fields(cls, hints: dict) -> None:
    """Compile fields, validators, and native specs for a model class.

    This is the shared logic used by both _ModelMeta.__new__ and model_rebuild().
    It expects cls to already have model_config, __dhi_private_attrs__, and
    __dhi_computed_fields__ set.
    """
    model_config = cls.model_config

    # Build field info and validators
    fields: dict[str, dict[str, Any]] = {}
    validators: dict[str, Any] = {}
    model_fields: dict[str, FieldInfo] = {}

    # Reserved attribute names that should not be treated as fields
    reserved_names = {
        "model_config",
        "model_fields",
        "model_computed_fields",
        "model_fields_set",
        "model_extra",
    }

    # Get the class namespace for defaults
    namespace = {}
    for klass in reversed(cls.__mro__):
        namespace.update(klass.__dict__)

    for field_name, annotation in hints.items():
        if field_name.startswith("_"):
            continue
        if field_name in reserved_names:
            continue
        # A ClassVar is a typed CLASS attribute and nothing else: it has no
        # per-instance value to validate, no place in model_fields, and no
        # default for __init__ to assign. Assigning one was the visible cost —
        # the generated __init__ wrote the class attribute into the instance
        # dict, which shadows a non-data descriptor declared that way and turns
        # every access on a constructed object into a read of the descriptor
        # itself rather than what it descends to.
        if is_classvar_annotation(annotation):
            continue

        base_type, constraints = _extract_constraints(annotation)

        # Check for class-level default
        default = namespace.get(field_name, _MISSING)
        default_factory = None
        # A column declared with database metadata only (`Field(primary_key=
        # True, auto=True)`, `Field(unique=True)`, `Field(foreign_key=...)`)
        # declares no default, yet the constructor is lenient about it so a
        # partial `Post(id=5)` or a not-yet-saved `User(username=...)` builds.
        # Omitted, such a field holds None — never the declaration itself.
        lenient = False

        # Handle Pydantic v2 `field: type = Field(...)` syntax —
        # the class attribute IS a FieldInfo, not a plain default value.
        # Extract the real default and merge it as both the field_info and
        # a constraint source (for min_length, pattern, etc.).
        if isinstance(default, FieldInfo):
            fi_from_default = default
            # Check if this FieldInfo has validation constraints (not just DB metadata).
            # DB-only FieldInfos (primary_key, foreign_key, etc.) should stay lenient
            # to allow partial model construction like Post(id=5).
            # FieldInfo is a slotted dataclass, so every validation constraint
            # below is always present — read them directly instead of by name.
            has_validation = any(
                v is not None
                for v in (
                    fi_from_default.gt,
                    fi_from_default.ge,
                    fi_from_default.lt,
                    fi_from_default.le,
                    fi_from_default.multiple_of,
                    fi_from_default.min_length,
                    fi_from_default.max_length,
                    fi_from_default.pattern,
                    fi_from_default.strip_whitespace,
                    fi_from_default.to_lower,
                    fi_from_default.to_upper,
                    fi_from_default.max_digits,
                    fi_from_default.decimal_places,
                    fi_from_default.strict,
                    fi_from_default.unique_items,
                    fi_from_default.allow_inf_nan,
                    fi_from_default.allow_control_chars,
                )
            )
            has_explicit_default = fi_from_default.default is not _MISSING

            if has_validation or has_explicit_default:
                # This is a validation schema field — extract the real default
                if has_explicit_default:
                    default = fi_from_default.default
                elif fi_from_default.default_factory is not None:
                    default_factory = fi_from_default.default_factory
                    default = default_factory  # Mark as not required
                else:
                    default = _MISSING  # Required field (no default)
                # Merge into constraints so _build_validator sees it
                constraints = list(constraints) + [fi_from_default]
            else:
                # DB-only FieldInfo — a constraint source, declaring no default
                # but not required either. It used to stand as its own default,
                # which put the one FieldInfo the class statement built on every
                # instance that omitted the column (`User(...).id` read as a
                # FieldInfo until save), and every reader of a column had to
                # unwrap it.
                constraints = list(constraints) + [fi_from_default]
                default = _MISSING
                lenient = True

        # Find the FieldInfo if present (from Annotated or from default above)
        field_info = None
        for c in constraints:
            if isinstance(c, FieldInfo):
                field_info = c
                if c.default is not _MISSING:
                    default = c.default
                if c.default_factory is not None:
                    default_factory = c.default_factory
                    default = default_factory  # Mark as not required
                break

        # Create FieldInfo if not present
        if field_info is None:
            field_info = FieldInfo(
                default=default if default is not _MISSING else _MISSING,
                default_factory=default_factory,
                annotation=annotation,
            )
        else:
            # Update annotation on existing FieldInfo
            field_info.annotation = annotation

        fields[field_name] = {
            "annotation": annotation,
            "base_type": base_type,
            "constraints": constraints,
            "default": default,
            "default_factory": default_factory,
            "required": default is _MISSING and default_factory is None and not lenient,
            "field_info": field_info,
        }
        validators[field_name] = _build_validator(
            field_name, base_type, constraints, model_config
        )
        model_fields[field_name] = field_info

    cls.__dhi_fields__ = fields
    cls.__dhi_validators__ = validators
    cls.__dhi_field_names__ = list(fields.keys())
    # The fields a string-shaped payload (a form post, a query string) is
    # coerced for, each mapped to the scalar it becomes. Decided here, once:
    # `model_validate_strings` used to unwrap every field's annotation per
    # call through `typing.get_origin`, which builds a tuple of typing's own
    # classes on every call — a reference taken on each of those shared,
    # ordinary objects per field per request. Pinned where it is built so a
    # rebuilt class's table is as immortal as the class statement's.
    string_coercions: dict[str, type] = {}
    for name, field_data in fields.items():
        target = _unwrap_optional(field_data["base_type"])
        # `Annotated[int, ...] | None` (a shared bounded type, made optional):
        # its scalar is the Annotated's, as for the bare `Annotated[int, ...]`
        # whose metadata `_extract_constraints` already took off.
        if get_origin(target) is Annotated:
            target = get_args(target)[0]
        if target is int or target is float or target is bool:
            string_coercions[name] = target
        elif target is dict or get_origin(target) is dict:
            # A mapping field sent as text (a form's textarea for a job's
            # arguments) is its JSON object; text that is not one is left for
            # the field to refuse by name.
            string_coercions[name] = dict
    cls.__dhi_string_coercions__ = immortal(string_coercions)
    spelled_key_fields: dict[str, type] = {}
    for name, field_validator in validators.items():
        # dynamic-attr: the tag `_build_validator` puts on a closure whose
        # field reads dict keys back through a key coercer; a closure has no
        # typed slot for it
        key_type = getattr(field_validator, "__dhi_spelled_key_type__", None)
        if key_type is not None:
            spelled_key_fields[name] = key_type
    cls.__dhi_spelled_key_fields__ = spelled_key_fields
    cls.model_fields = model_fields

    # Pre-compute flat field specs for fast __init__ (avoid dict lookups per-call)
    fast_fields = []
    for field_name, field_data in fields.items():
        fi = field_data.get("field_info")
        # Determine validation alias (validation_alias > alias)
        validation_alias = None
        if fi:
            validation_alias = fi.validation_alias or fi.alias
        if validation_alias is None:
            for c in field_data["constraints"]:
                if isinstance(c, FieldInfo):
                    validation_alias = c.validation_alias or c.alias
                    break
        # The value an omitted field is given: its default, or None for a
        # lenient field that declares none (the `_MISSING` a lenient field's
        # table entry holds is "no declared default", never a value).
        required = field_data["required"]
        declared_default = field_data["default"]
        fast_fields.append(
            (
                field_name,
                required,
                None
                if declared_default is _MISSING and not required
                else declared_default,
                field_data.get("default_factory"),
                validation_alias,
                validators[field_name],
                fi,  # Include FieldInfo for frozen/exclude checks
            )
        )
    cls.__dhi_fast_fields__ = tuple(fast_fields)

    # Try to build native init specs for batch C init (one Python->C call)
    native_init_specs = []
    nested_field_specs = []
    has_nested_or_complex = False

    # Trailing 0 in each is the nullable slot; these three shapes carry their
    # own None handling in the nested/list/union validators.
    _NESTED_DUMMY_CONSTRAINTS = (
        0,
        0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    # type_code 7 = list-of-models, type_code 8 = union of models
    _LIST_OF_MODELS_CONSTRAINTS = (
        7,
        0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
    )
    _UNION_CONSTRAINTS = (
        8,
        0,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        1,
        0,
        0,
        0,
        0,
        0,
        0,
    )

    for (
        field_name,
        required,
        default,
        default_factory,
        alias,
        validator,
        _fi,
    ) in fast_fields:
        # Only natively-compilable validators are tagged (see _build_validator);
        # custom/hybrid validators lack the tag, so presence is the native signal.
        # dynamic-attr: __dhi_native_plan__ is present only on natively-compilable validators
        plan: NativeFieldPlan | None = getattr(validator, "__dhi_native_plan__", None)
        field_data = fields[field_name]
        base_type = field_data["base_type"]
        annotation = field_data["annotation"]

        is_nested = _is_basemodel_subclass(base_type)

        # A default that must not be shared between instances is produced by a
        # call, and the native init makes that call. Both shapes reduce to one:
        # a declared `default_factory`, and a `list`/`dict`/`set` written as a
        # literal default, which is one object owned by the class and so has to
        # be copied per instance exactly as the Python path copies it. Before
        # this, either shape sent the whole class off the fast path — and the
        # `default="now()"` timestamp columns in this framework become a factory,
        # so it was not a rare shape.
        spec_factory: Callable[[], Any] | None = default_factory
        if spec_factory is None and isinstance(default, (list, dict, set)):
            spec_factory = _copied_default_factory(default)
        # With a factory present the stored default is the factory object
        # itself, which must never be handed to an instance as its value.
        spec_default = (
            None
            if spec_factory is not None
            else (default if default is not _MISSING else None)
        )

        # Detect List[Union[BaseModel...]] or List[BaseModel]
        list_of_models_types = None
        union_model_types = None
        type_origin = get_origin(base_type)
        if type_origin in (list, set, frozenset):
            type_args = get_args(base_type)
            if type_args:
                item_type = type_args[0]
                item_origin = get_origin(item_type)
                if item_origin is Union:
                    union_args = get_args(item_type)
                    non_none = [a for a in union_args if a is not type(None)]
                    if non_none and all(_is_basemodel_subclass(a) for a in non_none):
                        list_of_models_types = tuple(non_none)
                elif _is_basemodel_subclass(item_type):
                    list_of_models_types = (item_type,)
        # Detect Union[BaseModel...] (not Optional)
        elif type_origin is Union:
            type_args = get_args(base_type)
            non_none = [a for a in type_args if a is not type(None)]
            if len(non_none) > 1 and all(_is_basemodel_subclass(a) for a in non_none):
                union_model_types = tuple(non_none)

        if is_nested:
            native_init_specs.append(
                (
                    field_name,
                    alias,
                    required,
                    spec_default,
                    _NESTED_DUMMY_CONSTRAINTS,
                    base_type,
                    spec_factory,
                )
            )
        elif list_of_models_types is not None:
            # Extract length constraints from validator if present
            lom_constraints = list(_LIST_OF_MODELS_CONSTRAINTS)
            for c in field_data["constraints"]:
                if (
                    isinstance(c, FieldInfo)
                    or hasattr(c, "min_length")
                    and hasattr(c, "max_length")
                ):
                    if c.min_length is not None:
                        lom_constraints[7] = c.min_length
                    if c.max_length is not None:
                        lom_constraints[8] = c.max_length
            native_init_specs.append(
                (
                    field_name,
                    alias,
                    required,
                    spec_default,
                    tuple(lom_constraints),
                    list_of_models_types,  # tuple of types passed as 6th element
                    spec_factory,
                )
            )
        elif union_model_types is not None:
            native_init_specs.append(
                (
                    field_name,
                    alias,
                    required,
                    spec_default,
                    _UNION_CONSTRAINTS,
                    union_model_types,  # tuple of types
                    spec_factory,
                )
            )
        elif plan is not None and not is_nested:
            native_init_specs.append(
                (
                    field_name,
                    alias,
                    required,
                    spec_default,
                    plan.constraints,
                    # The enum class an enum field coerces to; None otherwise.
                    plan.carrier,
                    spec_factory,
                )
            )
        else:
            has_nested_or_complex = True
            nested_field_specs.append(
                (
                    field_name,
                    alias,
                    required,
                    default,
                    default_factory,
                    validator,
                    base_type,
                    is_nested,
                )
            )

    cls.__dhi_native_init_specs__ = (
        tuple(native_init_specs) if native_init_specs else None
    )
    cls.__dhi_nested_field_specs__ = (
        tuple(nested_field_specs) if nested_field_specs else None
    )
    cls.__dhi_has_nested_fields__ = has_nested_or_complex

    # Pre-compile into C structs for zero-overhead constraint access.
    #
    # The capsule is pinned where it is made. Every construction and every
    # native dump passes it to the native call, and passing it takes a
    # reference on it; `pin_class` pins the tables a class body declares but
    # not a capsule, so this one object stayed ordinary and every thread
    # building an instance of the model wrote its reference count. One
    # capsule per class statement (and per rebuild), so the set pinned is
    # bounded by the program text.
    if native_init_specs:
        cls.__dhi_compiled_specs__ = immortal(
            _dhi_native.compile_model_specs(tuple(native_init_specs))
        )
    else:
        cls.__dhi_compiled_specs__ = None

    # Track if we can use full native (no nested/complex fields)
    cls.__dhi_full_native__ = bool(native_init_specs) and not has_nested_or_complex

    # Update ultra-fast flag
    has_custom = cls.__dhi_has_custom_validators__
    cls.__dhi_use_ultra_fast__ = cls.__dhi_full_native__ and not has_custom

    # May a native dump stand in for the Python one on this class?
    #
    # Both native dumps — the dict one and the JSON one — walk the compiled
    # field specs and nothing else. So they can only answer for a class where
    # those specs ARE the whole answer, and three separate things put a value
    # outside them, each of which the Python dump handles and the specs do not
    # know about:
    #
    #   * a field the specs do not cover at all (`__dhi_full_native__` is
    #     exactly the statement that none stayed on the Python side),
    #   * a `@computed_field`, which is a property rather than a field and so
    #     appears in no spec — the native dump would silently omit it,
    #   * a `Field(exclude=True)`, which the specs carry like any other field —
    #     the native dump would silently EMIT it. That one is the reason this
    #     check is not merely a completeness nicety: `exclude=True` is how a
    #     model says a value must not leave the process, and a dump that
    #     ignores it publishes the thing it was told to withhold.
    #
    # A fourth, `extra` values held on the instance rather than the class, is
    # per-instance and so is checked at the call site instead.
    #
    # And a fifth: a `dict[SomeEnum, V]` field. Its keys are spelled as their
    # member's value, which needs the enum class; the native writer knows a
    # key-coerced dict only as such (it would refuse an IntEnum key), so the
    # Python writer, which reads the key type from `__dhi_spelled_key_fields__`,
    # answers for that class.
    cls.__dhi_native_dump_ok__ = (
        cls.__dhi_full_native__
        and not cls.__dhi_computed_fields__
        and not any(info.exclude for info in cls.model_fields.values())
        and not any(
            isinstance(key_type, enum.EnumType)
            for key_type in cls.__dhi_spelled_key_fields__.values()
        )
    )

    # The config and field table this compilation just produced are exactly
    # what an assignment used to re-read per write, so the answer is settled
    # here, where they are known to be final.
    _build_attr_write_plan(cls)


# ── JSON Schema generation ─────────────────────────────────────────────────
#
# A JSON Schema document is recursive and open-vocabulary: a node's values are
# JSON scalars, nested nodes, or lists of either, and which keys appear depends
# on arbitrary user annotations rather than on any closed shape we own. `object`
# is the honest element type at this one meta-programming boundary — the same
# alias the OpenAPI generator uses, for the same reason.
JsonSchemaNode = dict[str, object]

# Exact-type lookup: `bool` must not be reached through `int`, and `datetime`
# must not be reached through `date`, so this is keyed on identity, never
# issubclass. Every value here is the JSON shape the matching Python value
# takes after model_dump(mode="json") — Decimal/UUID/datetime all stringify.
_JSON_SCHEMA_SCALARS: frozendict[type, JsonSchemaNode] = frozendict(
    {
        bool: {"type": "boolean"},
        int: {"type": "integer"},
        float: {"type": "number"},
        str: {"type": "string"},
        bytes: {"type": "string", "format": "binary"},
        Decimal: {"type": "string", "format": "decimal"},
        datetime.datetime: {"type": "string", "format": "date-time"},
        datetime.date: {"type": "string", "format": "date"},
        datetime.time: {"type": "string", "format": "time"},
        datetime.timedelta: {"type": "string", "format": "duration"},
        uuid.UUID: {"type": "string", "format": "uuid"},
        type(None): {"type": "null"},
    }
)

_ARRAY_ORIGINS: frozenset[type] = frozenset(
    {list, set, frozenset, tuple, Sequence, MutableSequence, AbcSet}
)
_UNIQUE_ARRAY_ORIGINS: frozenset[type] = frozenset({set, frozenset, AbcSet})
_MAPPING_ORIGINS: frozenset[type] = frozenset(
    {dict, frozendict, Mapping, MutableMapping}
)


def _is_json_serializable(value: object) -> bool:
    """Whether a default can be embedded in a schema document verbatim.

    A field declared with `default_factory` stores the factory itself as its
    default, and a database-only field declares none (`_MISSING`); neither is
    a JSON value, so neither belongs in the emitted schema.
    """
    try:
        _stdlib_json.dumps(value)
    except TypeError, ValueError:
        return False
    return True


def _enum_json_schema(enum_cls: type[enum.Enum]) -> JsonSchemaNode:
    """Render an Enum class as an `enum` node, typed when values agree."""
    values = [member.value for member in enum_cls]
    node: JsonSchemaNode = {"title": enum_cls.__name__, "enum": values}
    value_types = {type(v) for v in values}
    if len(value_types) == 1:
        scalar = _JSON_SCHEMA_SCALARS.get(next(iter(value_types)))
        if scalar is not None:
            node["type"] = scalar["type"]
    return node


def _apply_schema_constraints(schema: JsonSchemaNode, constraints: list[Any]) -> None:
    """Fold the constraint metadata of one field onto its schema node.

    Length constraints change keyword depending on what they constrain: on an
    array node `min_length`/`max_length` count elements (`minItems`/`maxItems`),
    on a string node they count characters (`minLength`/`maxLength`).
    """
    is_array = schema.get("type") == "array"
    min_key = "minItems" if is_array else "minLength"
    max_key = "maxItems" if is_array else "maxLength"

    for c in constraints:
        if isinstance(c, Gt):
            schema["exclusiveMinimum"] = c.gt
        elif isinstance(c, Ge):
            schema["minimum"] = c.ge
        elif isinstance(c, Lt):
            schema["exclusiveMaximum"] = c.lt
        elif isinstance(c, Le):
            schema["maximum"] = c.le
        elif isinstance(c, MultipleOf):
            schema["multipleOf"] = c.multiple_of
        elif isinstance(c, MinLength):
            schema[min_key] = c.min_length
        elif isinstance(c, MaxLength):
            schema[max_key] = c.max_length
        elif isinstance(c, Pattern):
            schema["pattern"] = c.pattern
        elif isinstance(c, UniqueItems):
            schema["uniqueItems"] = c.unique_items
        elif isinstance(c, StringConstraints):
            if c.min_length is not None:
                schema[min_key] = c.min_length
            if c.max_length is not None:
                schema[max_key] = c.max_length
            if c.pattern is not None:
                schema["pattern"] = c.pattern
        elif isinstance(c, FieldInfo):
            if c.gt is not None:
                schema["exclusiveMinimum"] = c.gt
            if c.ge is not None:
                schema["minimum"] = c.ge
            if c.lt is not None:
                schema["exclusiveMaximum"] = c.lt
            if c.le is not None:
                schema["maximum"] = c.le
            if c.multiple_of is not None:
                schema["multipleOf"] = c.multiple_of
            if c.min_length is not None:
                schema[min_key] = c.min_length
            if c.max_length is not None:
                schema[max_key] = c.max_length
            if c.pattern is not None:
                schema["pattern"] = c.pattern
            if c.unique_items is not None:
                schema["uniqueItems"] = c.unique_items
            if c.title:
                schema["title"] = c.title
            if c.description:
                schema["description"] = c.description
            if c.examples:
                schema["examples"] = c.examples
            if c.json_schema_extra:
                schema.update(c.json_schema_extra)


def _model_ref(
    model_cls: type,
    *,
    definitions: dict[str, JsonSchemaNode],
    referenced: set[str],
    ref_template: str,
    by_alias: bool,
) -> JsonSchemaNode:
    """Register a nested model in `definitions` and return a `$ref` to it."""
    name = model_cls.__name__
    if name not in definitions:
        # Reserve the slot BEFORE recursing. A self-referential model
        # (Node.child: Node) or a cycle (A→B→A) then finds the name already
        # taken and emits a $ref instead of recursing forever.
        definitions[name] = {}
        definitions[name] = _model_to_json_schema(
            model_cls,
            definitions=definitions,
            referenced=referenced,
            ref_template=ref_template,
            by_alias=by_alias,
        )
    referenced.add(name)
    return {"$ref": ref_template.format(model=name)}


def _type_to_json_schema(
    typ: TypeForm[object],
    *,
    definitions: dict[str, JsonSchemaNode],
    referenced: set[str],
    ref_template: str,
    by_alias: bool,
) -> JsonSchemaNode:
    """Render a single (already constraint-stripped) type as a schema node."""
    if typ is Any:
        return {}  # an empty schema accepts anything
    if typ is None:
        return {"type": "null"}

    scalar = _JSON_SCHEMA_SCALARS.get(typ)
    if scalar is not None:
        return dict(scalar)

    if _is_basemodel_subclass(typ):
        return _model_ref(
            typ,
            definitions=definitions,
            referenced=referenced,
            ref_template=ref_template,
            by_alias=by_alias,
        )

    if isinstance(typ, type) and issubclass(typ, enum.Enum):
        return _enum_json_schema(typ)

    origin = get_origin(typ)
    if origin is Literal:
        values = list(get_args(typ))
        node: JsonSchemaNode = {"enum": values}
        value_types = {type(v) for v in values}
        if len(value_types) == 1:
            literal_scalar = _JSON_SCHEMA_SCALARS.get(next(iter(value_types)))
            if literal_scalar is not None:
                node["type"] = literal_scalar["type"]
        return node

    if origin is Union or origin is UnionType:
        return {
            "anyOf": [
                _annotation_to_json_schema(
                    arg,
                    definitions=definitions,
                    referenced=referenced,
                    ref_template=ref_template,
                    by_alias=by_alias,
                )
                for arg in get_args(typ)
            ]
        }

    if origin is not None:
        args = get_args(typ)
        if origin in _MAPPING_ORIGINS:
            node = {"type": "object"}
            if len(args) == 2 and args[1] is not Any:
                node["additionalProperties"] = _annotation_to_json_schema(
                    args[1],
                    definitions=definitions,
                    referenced=referenced,
                    ref_template=ref_template,
                    by_alias=by_alias,
                )
            return node
        if origin in _ARRAY_ORIGINS:
            node = {"type": "array"}
            fixed_tuple = origin is tuple and bool(args) and args[-1] is not Ellipsis
            if fixed_tuple:
                # tuple[int, str] is a positional 2-element array, not a
                # homogeneous list — JSON Schema spells that `prefixItems`.
                node["prefixItems"] = [
                    _annotation_to_json_schema(
                        arg,
                        definitions=definitions,
                        referenced=referenced,
                        ref_template=ref_template,
                        by_alias=by_alias,
                    )
                    for arg in args
                ]
                node["minItems"] = len(args)
                node["maxItems"] = len(args)
            elif args and args[0] is not Any and args[0] is not Ellipsis:
                node["items"] = _annotation_to_json_schema(
                    args[0],
                    definitions=definitions,
                    referenced=referenced,
                    ref_template=ref_template,
                    by_alias=by_alias,
                )
            if origin in _UNIQUE_ARRAY_ORIGINS:
                node["uniqueItems"] = True
            return node

    # Bare, unparameterized containers.
    if typ is list or typ is tuple:
        return {"type": "array"}
    if typ is set or typ is frozenset:
        return {"type": "array", "uniqueItems": True}
    if typ is dict or typ is frozendict:
        return {"type": "object"}

    # Anything else stringifies on the way out (model_dump falls back to str).
    return {"type": "string"}


def _annotation_to_json_schema(
    annotation: TypeForm[object],
    *,
    definitions: dict[str, JsonSchemaNode],
    referenced: set[str],
    ref_template: str,
    by_alias: bool,
) -> JsonSchemaNode:
    """Render an annotation, unwrapping Annotated and folding its constraints."""
    base_type, constraints = _extract_constraints(annotation)
    node = _type_to_json_schema(
        base_type,
        definitions=definitions,
        referenced=referenced,
        ref_template=ref_template,
        by_alias=by_alias,
    )
    if constraints:
        _apply_schema_constraints(node, constraints)
    return node


def _model_to_json_schema(
    model_cls: type,
    *,
    definitions: dict[str, JsonSchemaNode],
    referenced: set[str],
    ref_template: str,
    by_alias: bool,
) -> JsonSchemaNode:
    """Render one model class as an `object` schema node."""
    properties: dict[str, JsonSchemaNode] = {}
    required: list[str] = []

    for field_name, field_data in model_cls.__dhi_fields__.items():
        prop = _type_to_json_schema(
            field_data["base_type"],
            definitions=definitions,
            referenced=referenced,
            ref_template=ref_template,
            by_alias=by_alias,
        )
        _apply_schema_constraints(prop, field_data["constraints"])

        if not field_data["required"]:
            default = field_data["default"]
            if _is_json_serializable(default):
                prop["default"] = default

        field_info: FieldInfo = field_data["field_info"]
        key = field_info.alias if (by_alias and field_info.alias) else field_name
        properties[key] = prop
        if field_data["required"]:
            required.append(key)

    return {
        "title": model_cls.__name__,
        "type": "object",
        "properties": properties,
        "required": required,
    }


# Reference to the generic BaseModel.__init__, pinned once BaseModel is defined.
# The metaclass uses it to (a) recognize a dhi-managed __init__ that is safe to
# override and (b) pin the generic init on classes that don't qualify for the
# specialized fast init (so they don't inherit a parent's spec-capturing closure).
_GENERIC_INIT = None


# The body of the specialised ``__init__``, compiled once and executed per class
# into that class's own namespace (see ``_make_fast_init``). Fixed text; nothing
# is interpolated into it.
_FAST_INIT_CODE = compile(
    "def __init__(self, **kwargs):\n"
    "    result = _init_model_full(self, kwargs, _compiled, _extra_mode)\n"
    "    if result is not None:\n"
    "        raise ValidationErrors([ValidationError(f, m) for f, m in result])\n",
    "<hyperdjango model fast __init__>",
    "exec",
)


def _make_fast_init(compiled, extra_mode):
    """Specialized ``__init__`` for ultra-fast classes that need no post-init.

    Binds the compiled native specs + extra-mode once so the hot path avoids
    the generic ``__init__``'s per-call ``type(self)`` plus the
    ``__dhi_use_ultra_fast__`` / ``__dhi_compiled_specs__`` /
    ``__dhi_extra_mode_int__`` / ``__dhi_needs_post_init__`` class-attribute
    lookups. Same result, less per-call overhead.

    How they are bound is the whole of this function. It used to be a nested
    function closing over the two values, and a nested function is ordinary
    twice over: the interpreter gives deferred reference counting only to a
    function defined at a module's or class's top level, so every construction
    took a reference on the ``__init__`` object itself when the type call
    looked it up, and each read of a closure cell is a read of one object
    every constructing thread shares, whatever the cell holds. Measured with
    ``scripts/bench_validation_slowpaths_scaling.py`` at twenty-four threads:
    nested closure 29 % of the machine's control, the same closure pinned
    30 %, a pinned function reading positional-only defaults 87 %. Defaults
    would let a positional argument land in them, though, and a model
    constructed positionally must go on raising ``TypeError``.

    So the function is compiled at module level — from ``_FAST_INIT_CODE``,
    into a namespace of this class's own whose globals are the two values —
    which makes it a top-level function (deferred) with plain global reads,
    and both it and the namespace are pinned: one of each per class statement
    (and per rebuild), bounded by the program text.
    """
    namespace: dict[str, object] = {
        "__name__": __name__,
        "_init_model_full": _dhi_native.init_model_full,
        "_compiled": compiled,
        "_extra_mode": extra_mode,
        "ValidationErrors": ValidationErrors,
        "ValidationError": ValidationError,
    }
    exec(_FAST_INIT_CODE, namespace)  # noqa: S102 — fixed text, nothing interpolated
    init = namespace["__init__"]
    init._dhi_managed = True
    immortalize_values(namespace)
    immortal(namespace)
    return immortal(init)


def _make_deferred_init(cls):
    """``__init__`` for a class still waiting on a name its annotations use.

    One more resolution attempt — the module namespace may have gained the name
    since the class was created — and then either the real ``__init__`` that the
    successful attempt installed, or a raise naming the field and the fix. What
    it never does is construct an instance with the field silently missing.
    """

    def __init__(self, **kwargs: Any) -> None:
        _resolve_now_or_raise(cls)
        resolved_init = cls.__init__
        if resolved_init is __init__:
            # Unreachable while _resolve_now_or_raise either installs a new
            # __init__ or raises; asserted rather than looped into.
            raise UnresolvedAnnotationError(
                f"{cls.__name__}: annotations resolved but no __init__ was installed"
            )
        resolved_init(self, **kwargs)

    __init__._dhi_managed = True
    return __init__


def _install_managed_init(cls) -> None:
    """Pick the ``__init__`` a class gets, and never displace a user's own.

    A user-written ``__init__`` anywhere in the MRO is untagged, so this leaves
    it alone; every ``__init__`` this module generates carries the tag. Running
    it again after a rebuild is what lets a class that was waiting on a name
    pick up the fast path once the name exists.
    """
    # dynamic-attr: the inherited __init__ is either a user function (untagged)
    # or one of ours (tagged _dhi_managed); the tag is the only way to tell
    if not getattr(cls.__init__, "_dhi_managed", False):
        return
    if cls.__dhi_unresolved_fields__:
        cls.__init__ = _make_deferred_init(cls)
    elif cls.__dhi_use_ultra_fast__ and not cls.__dhi_needs_post_init__:
        cls.__init__ = _make_fast_init(
            cls.__dhi_compiled_specs__, cls.__dhi_extra_mode_int__
        )
    elif _GENERIC_INIT is not None:
        cls.__init__ = _GENERIC_INIT


@dataclass(frozen=True, slots=True)
class DumpOptions:
    """The options of a ``model_dump`` / ``model_dump_json`` call that apply
    to every model inside the dump as well, at any depth: a nested model is
    dumped by the same rules as the one that holds it (``include`` and
    ``exclude`` name the outer model's own fields and stay with it)."""

    by_alias: bool = False
    exclude_unset: bool = False
    exclude_defaults: bool = False
    exclude_none: bool = False


pin_class(DumpOptions)

# The options of a call that sets none of them — the common case, built once.
_NO_DUMP_OPTIONS = DumpOptions()


def _dump_nested(
    value: BaseModel, mode: Literal["json", "python"], options: DumpOptions
) -> dict[str, Any]:
    """A model inside a dump: its own ``model_dump`` under the options of the
    call that reached it. A module function, not a staticmethod reached
    through ``self``: that lookup goes through the shared class's descriptor
    on every nested model."""
    return value.model_dump(
        mode=mode,
        by_alias=options.by_alias,
        exclude_unset=options.exclude_unset,
        exclude_defaults=options.exclude_defaults,
        exclude_none=options.exclude_none,
    )


def _json_key(key: Any, key_type: type | None) -> str:
    """A dict key in the JSON form: a str as itself, a spelled key's text,
    and a TypeError for any other key."""
    if isinstance(key, str):
        return key
    if key_type is not None:
        text = spelled_key_text(key, key_type)
        if text is not None:
            return text
    raise TypeError(
        f"a JSON object key must be str, not {type(key).__name__}: "
        "it would read back as its text"
    )


def serialize_for_json(
    value: Any,
    key_type: type | None = None,
    options: DumpOptions = _NO_DUMP_OPTIONS,
) -> Any:
    """Convert a value to JSON-compatible types.

    The one JSON-form writer of the Python engine: ``model_dump(mode="json")``
    reads a field through it, and the ORM writes a JSON column's stored form
    through it, so a value a model dumps and a value a row stores are one
    spelling.

    A JSON object key is a string. A non-str key is spelled as its text
    (``spelled_key_text``) only under ``key_type`` — a top-level key of a
    ``dict[key_type, V]`` field whose reader coerces that text back — and
    refused everywhere else: a None key, a key under a bare ``dict`` or
    ``dict[str, V]``, and any key of a nested dict would read back as a
    str. The native model writer applies the same rule with the same
    message.

    A model met anywhere inside the value is its own JSON form
    (``model_dump(mode="json")``) under ``options``, the options of the
    call being answered, which applies ITS fields' rules — its own key
    types among them — at any depth."""
    # An enum serializes as the value it was declared with, which is also
    # the value it round-trips from. It has to be tested before the scalar
    # branch, or a StrEnum/IntEnum member would slip through as itself and
    # a plain Enum would fall all the way to str(), which renders
    # "Colour.RED" rather than "red".
    if isinstance(value, enum.Enum):
        return serialize_for_json(value.value, None, options)
    # A model inside an untyped container: its JSON form, as the native
    # model writer writes it, under the options of the outer call. str()
    # of it was its repr, which reads back as a string.
    if isinstance(value, BaseModel):
        return _dump_nested(value, "json", options)
    # A non-finite float stays the float. Every JSON writer here spells it
    # as the bare `NaN` / `Infinity` / `-Infinity` token, which json.loads
    # and the platform's parser read back as the same float; replacing it
    # with a quoted string would hand the reader a str, and `None` would
    # delete it.
    if isinstance(value, (str, int, float, bool, type(None))):
        return value
    # Bytes are their UTF-8 text, which a bytes field reads back as the
    # same bytes. Bytes that are not UTF-8 have no such text: replacing the
    # bad bytes would hand back different bytes, so they are refused. The
    # native model writer refuses them with the same message.
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("bytes that are not UTF-8 have no JSON form") from None
    if isinstance(value, (list, tuple)):
        return [serialize_for_json(v, None, options) for v in value]
    # A frozendict is a JSON object like a dict (it is not a dict subclass, so
    # on its own it fell to str() and rendered `frozendict({...})` into the
    # document); a `frozendict[K, V]` field reads the object back as one.
    if isinstance(value, _MAPPINGS):
        return {
            _json_key(k, key_type): serialize_for_json(v, None, options)
            for k, v in value.items()
        }
    # frozenset alongside set: a frozenset is NOT a set subclass, so on its
    # own the `set` branch missed it and it fell all the way to str(),
    # rendering `frozenset({'a'})` into a document. An array is the only
    # JSON shape either of them has.
    if isinstance(value, (set, frozenset)):
        return [serialize_for_json(v, None, options) for v in value]
    # Decimal, UUID and the address types as their str; a timedelta as its
    # ISO 8601 duration — the forms the field's coercion reads back.
    form = json_form(value)
    if form is not None:
        return form
    # A datetime in a ZoneInfo zone carries the zone's name after its
    # offset (RFC 9557), which the field's coercion reads back.
    # A zone the text cannot carry — a non-ZoneInfo, non-`timezone`
    # tzinfo, or a ZoneInfo on a time — is refused by name.
    if isinstance(value, datetime.datetime):
        return format_datetime(value)
    if isinstance(value, datetime.time):
        return format_time(value)
    if isinstance(value, datetime.date):
        return format_date(value)
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if hasattr(value, "__str__"):
        return str(value)
    return value


def _python_form(value: Any, options: DumpOptions) -> Any:
    """A value inside a python-mode dump: every model in it, at any depth, is
    its own ``model_dump()`` under ``options``, and every container holding
    one is rebuilt around it — a list as a new list, a dict as a new dict with
    the same keys, a frozendict as a frozendict, a tuple as a tuple, a set as
    a set and a frozenset as a frozenset (subclasses as the base container).
    The dump never shares a
    container with the model, so changing the dump leaves the model as it
    was. A set member that dumps to a dict is unhashable and raises
    TypeError, as pydantic's python-mode dump does. Anything else is itself.
    The native python-mode dump (``dump_model_compiled``) makes the same
    values."""
    if isinstance(value, BaseModel):
        return _dump_nested(value, "python", options)
    if isinstance(value, list):
        return [_python_form(v, options) for v in value]
    if isinstance(value, dict):
        return {k: _python_form(v, options) for k, v in value.items()}
    if isinstance(value, frozendict):
        return frozendict({k: _python_form(v, options) for k, v in value.items()})
    if isinstance(value, tuple):
        return tuple([_python_form(v, options) for v in value])
    if isinstance(value, frozenset):
        return frozenset([_python_form(v, options) for v in value])
    if isinstance(value, set):
        return {_python_form(v, options) for v in value}
    return value


class _ModelMeta(type):
    """Metaclass for BaseModel that compiles validators at class creation."""

    def __new__(mcs, name: str, bases: tuple, namespace: dict) -> type:
        cls = super().__new__(mcs, name, bases, namespace)

        if name == "BaseModel":
            # Set default values for the base class
            cls.__dhi_compiled_specs__ = None
            cls.__dhi_has_custom_validators__ = False
            cls.__dhi_private_attrs__ = {}
            cls.__dhi_has_post_init__ = False
            cls.__dhi_extra_mode_int__ = 0
            cls.__dhi_needs_post_init__ = False
            cls.__dhi_nested_field_specs__ = None
            cls.__dhi_has_nested_fields__ = False
            cls.__dhi_full_native__ = False
            cls.__dhi_use_ultra_fast__ = False
            cls.__dhi_native_dump_ok__ = False
            cls.__dhi_known_kwarg_keys__ = frozenset()
            cls.__dhi_unresolved_fields__ = ()
            # Empty-but-present defaults so direct attribute access on any
            # BaseModel (including a bare BaseModel instance) is well-defined.
            # Subclasses overwrite these in _compile_model_fields /
            # __init_subclass__. (Deliberately NOT setting __dhi_fields__ here:
            # model_rebuild reads its absence as "this class has never been
            # compiled" and so must not find one on the base.)
            cls.__dhi_computed_fields__ = {}
            cls.model_computed_fields = {}
            cls.__dhi_field_validator_funcs__ = {}
            cls.__dhi_model_validators_before__ = ()
            cls.__dhi_model_validators_after__ = ()
            # BaseModel declares no field and no config, so it guards nothing
            # and its own writers stay where the class body put them: the
            # module globals that name them are bound once this class
            # statement returns, and a subclass is what gets a route chosen.
            cls.__dhi_attr_write_plan__ = _UNGUARDED_PLAN
            cls.__dhi_model_frozen__ = False
            return cls

        # Get model_config from class or inherit from parent
        model_config: ConfigDict | None = namespace.get("model_config")
        if model_config is None:
            for base in bases:
                if hasattr(base, "model_config") and base.model_config is not None:
                    model_config = base.model_config
                    break
        cls.model_config = model_config

        # Get type hints including Annotated metadata
        # Pass module globals + class itself as localns for forward/self references
        resolution = _resolve_hints(cls)
        hints = resolution.hints
        cls.__dhi_unresolved_fields__ = resolution.unresolved

        # Collect private attributes (underscore-prefixed with PrivateAttr)
        private_attrs: dict[str, PrivateAttr] = {}
        for attr_name, attr_value in namespace.items():
            if (
                attr_name.startswith("_")
                and not attr_name.startswith("__")
                and isinstance(attr_value, PrivateAttr)
            ):
                private_attrs[attr_name] = attr_value
        cls.__dhi_private_attrs__ = private_attrs

        # Collect computed fields
        computed_fields: dict[str, ComputedFieldInfo] = {}
        for attr_name, attr_value in namespace.items():
            if isinstance(attr_value, ComputedFieldInfo):
                computed_fields[attr_name] = attr_value
                # dynamic-attr: attr_name is a user-declared @computed_field method name, unknown at framework-authoring time
                setattr(cls, attr_name, attr_value.wrapped_property)
        cls.__dhi_computed_fields__ = computed_fields
        cls.model_computed_fields = computed_fields

        # Compile fields, validators, and native specs
        _compile_model_fields(cls, hints)

        # Check if model_post_init is overridden (for optimization)
        has_post_init = "model_post_init" in namespace
        cls.__dhi_has_post_init__ = has_post_init

        # Pre-compute extra_mode as int for fast native path (0=ignore, 1=forbid, 2=allow)
        extra_mode_str = get_config_value(model_config, "extra", "ignore")
        cls.__dhi_extra_mode_int__ = {"ignore": 0, "forbid": 1, "allow": 2}.get(
            extra_mode_str, 0
        )

        # Every keyword a caller may legitimately pass: field names plus the
        # aliases they can also arrive under. The hybrid __init__ decides
        # "extra" itself using this, because the native step it calls first
        # knows only the fields that compiled natively — under `extra="forbid"`
        # it would otherwise report the class's OWN nested field as an extra
        # input and reject a perfectly valid payload.
        known_keys: set[str] = set()
        for native_spec in cls.__dhi_native_init_specs__ or ():
            known_keys.add(native_spec[0])
            if native_spec[1]:
                known_keys.add(native_spec[1])
        for nested_spec in cls.__dhi_nested_field_specs__ or ():
            known_keys.add(nested_spec[0])
            if nested_spec[1]:
                known_keys.add(nested_spec[1])
        cls.__dhi_known_kwarg_keys__ = frozenset(known_keys)

        # Combined flag: needs any post-init processing (private attrs or post_init override)
        cls.__dhi_needs_post_init__ = bool(private_attrs) or has_post_init

        # Install a specialized fast __init__ when safe. Ultra-fast +
        # no-post-init classes get the spec-capturing closure; everything else
        # is pinned to the generic init so it can't inherit a parent's closure
        # (which captured the parent's specs, not ours); a class still waiting
        # on a name gets the one that resolves or refuses.
        _install_managed_init(cls)

        # A name an annotation used may only become defined further down the
        # module — the mutual pair `A` referencing `B` and `B` referencing `A`
        # is the ordinary case. The class that completes such a cycle is itself
        # a model, so ITS creation is the event that resolves the one waiting,
        # and it has to be handed over by name: the class statement binds it in
        # the module only after this metaclass returns.
        if _PENDING_RESOLUTION:
            _retry_pending_resolution({name: cls})
        if resolution.unresolved:
            _PENDING_RESOLUTION.append(cls)

        # Every model and every plain schema, not only the ORM's models: a
        # serializer asks `isinstance(row, dict)` of one of these per field per
        # row and gets False, which walks this class's MRO; a read of a name the
        # instance does not hold falls through to the class dict. Both are
        # reference counts on objects every thread shares unless the class
        # statement takes them out, which is what this does. The set is bounded
        # by the program text — one class statement, one pin — and a model
        # class is additionally in the model registry, which is never emptied.
        pin_class(cls)

        return cls


# `isinstance(x, SomeModel)` — the first question `model_validate` asks, and
# one serializers and guards ask of rows — does not take the plain-type fast
# path, because a model's type is this metaclass rather than `type`: the
# interpreter looks `__instancecheck__` up on the metaclass and takes a
# reference on what it finds, which is `type`'s own method descriptor, an
# ordinary object. Measured on its own at 10 % of the machine's control across
# twenty-four threads (`scripts/bench_validation_slowpaths_scaling.py`,
# `mvs_isinstance_model_class`). The metaclass and its MRO are process-lifetime
# and pinned here; the two descriptors the lookup lands on are pinned for every
# metaclass in `hyperdjango.immortal`.
pin_class(_ModelMeta)


def _model_validate[T: "BaseModel"](cls: type[T], obj: Any, from_attributes: bool) -> T:
    """The body of ``BaseModel.model_validate``, as a module function.

    ``model_validate_strings`` calls it directly: reaching the classmethod
    by name builds a bound method holding the class on every call, and a
    form post or a query-string schema validates on every request.
    """
    # Handle model instances
    if isinstance(obj, cls):
        return obj

    # Handle from_attributes (ORM mode)
    if (
        from_attributes or get_config_value(cls.model_config, "from_attributes", False)
    ) and hasattr(obj, "__dict__"):
        data = {}
        for field_name in cls.__dhi_field_names__:
            if hasattr(obj, field_name):
                # dynamic-attr: from_attributes/ORM mode reads fields off an arbitrary source object by runtime field name
                data[field_name] = getattr(obj, field_name)
        return cls(**data)

    # A frozendict is a mapping read like a dict. The native init and the
    # keyword protocol both take a dict, so its items are handed over in one.
    if isinstance(obj, frozendict):
        obj = dict(obj)

    # Handle dict input - FAST PATH: bypass **kwargs unpacking
    if isinstance(obj, dict):
        # Fast path for simple models with native init
        compiled = cls.__dhi_compiled_specs__
        if (
            compiled is not None
            and cls.__dhi_full_native__
            and not cls.__dhi_has_custom_validators__
        ):
            instance = object.__new__(cls)
            result = _dhi_native.init_model_full(
                instance, obj, compiled, cls.__dhi_extra_mode_int__
            )
            if result is None:
                if cls.__dhi_needs_post_init__:
                    if cls.__dhi_private_attrs__:
                        instance._init_private_attrs()
                    if cls.__dhi_has_post_init__:
                        instance.model_post_init(None)
                return instance
            errors = [ValidationError(f, m) for f, m in result]
            raise ValidationErrors(errors)
        # Standard path
        return cls(**obj)

    raise ValidationError(
        "__root__", f"Expected dict or {cls.__name__}, got {type(obj).__name__}"
    )


def _model_validate_strings[T: "BaseModel"](
    cls: type[T], obj: Mapping[str, Any], strict: bool | None
) -> T:
    """The body of ``BaseModel.model_validate_strings``, as a module function.

    Each string whose field is an int, float, bool or mapping (per the
    class's pinned ``__dhi_string_coercions__``; a mapping's text is its JSON
    object) is converted before validation; an empty string for an int,
    float or mapping is dropped so the field's default applies, and
    a string the conversion refuses is left as it came for validation to
    reject by name. A plain ``try``/``except`` rather than
    ``contextlib.suppress``: the context manager was an instance of an
    ordinary stdlib class built per coerced field, which takes a reference on
    that shared class every time.
    """
    data = dict(obj)
    if not strict:
        coercions = cls.__dhi_string_coercions__
        for key, value in tuple(data.items()):
            target = coercions.get(key)
            if target is None or not isinstance(value, str):
                continue
            if target is bool:
                # A spelling parse_bool does not know is left as the string
                # it came as, and the bool field refuses it by name — never
                # read as False.
                try:
                    data[key] = parse_bool(value)
                except ValueError:
                    continue
            elif value == "":
                # Empty int/float/mapping → remove so the default applies.
                del data[key]
            elif target is dict:
                # JSON object text; anything else stays the string it came
                # as and the mapping field refuses it by name.
                try:
                    data[key] = fast_json_loads(value)
                except ValueError:
                    continue
            else:
                try:
                    coerced = target(value)
                except ValueError, TypeError:
                    continue
                data[key] = coerced
    return _model_validate(cls, data, False)


class BaseModel(metaclass=_ModelMeta):
    """High-performance validated model - Pydantic v2 compatible API.

    Define models with type annotations and constraints. Data is validated
    on instantiation.

    Full Pydantic v2 API compatibility including:
    - model_validate, model_validate_json, model_construct
    - model_dump (with mode, by_alias, exclude_unset, exclude_defaults, exclude_none)
    - model_fields, model_fields_set, model_extra, model_computed_fields
    - model_config (ConfigDict support)
    - model_post_init hook

    Example:
        from typing import Annotated
        from dhi import BaseModel, Field, PositiveInt, ConfigDict

        class User(BaseModel):
            model_config = ConfigDict(frozen=True)

            name: Annotated[str, Field(min_length=1, max_length=100)]
            age: PositiveInt
            email: str
            score: Annotated[float, Field(ge=0, le=100)] = 0.0

        user = User(name="Alice", age=25, email="alice@example.com")
        assert user.name == "Alice"
        assert user.model_dump() == {"name": "Alice", "age": 25, "email": "alice@example.com", "score": 0.0}
        assert "name" in user.model_fields_set
    """

    # Class-level attributes set by metaclass
    __dhi_fields__: ClassVar[dict[str, dict[str, Any]]]
    __dhi_validators__: ClassVar[dict[str, Any]]
    __dhi_field_names__: ClassVar[list[str]]
    # Field name → the scalar (int, float or bool) `model_validate_strings`
    # coerces that field's string to; str fields and everything else absent.
    __dhi_string_coercions__: ClassVar[dict[str, type]]
    # The `dict[K, V]` fields whose JSON form spells a non-str key as its text,
    # each mapped to K, because their reader coerces the text back to K (int,
    # float, bool, Decimal, UUID, an enum). Every other non-str key has no
    # reader and is refused.
    __dhi_spelled_key_fields__: ClassVar[dict[str, type]]
    __dhi_private_attrs__: ClassVar[dict[str, PrivateAttr]]
    __dhi_computed_fields__: ClassVar[dict[str, ComputedFieldInfo]]
    # Fields whose annotation named a type that did not exist when the class
    # was compiled. Empty on every healthy class; non-empty means the class
    # refuses to construct until one more resolution attempt succeeds.
    __dhi_unresolved_fields__: ClassVar[tuple[str, ...]]

    # Pydantic v2 compatible class attributes
    model_config: ClassVar[ConfigDict | None] = None
    model_fields: ClassVar[dict[str, FieldInfo]]
    model_computed_fields: ClassVar[dict[str, ComputedFieldInfo]]

    # Instance attributes
    __pydantic_private__: dict[str, Any] | None
    __pydantic_extra__: dict[str, Any] | None
    __pydantic_fields_set__: set[str]

    def __init__(self, **kwargs: Any) -> None:
        cls = type(self)

        # --- ULTRA-FAST PATH: Full native init (handles EVERYTHING in C) ---
        if cls.__dhi_use_ultra_fast__:
            result = _dhi_native.init_model_full(
                self, kwargs, cls.__dhi_compiled_specs__, cls.__dhi_extra_mode_int__
            )
            if result is None:
                # Success! C code already set __pydantic_fields_set__, __pydantic_extra__, __pydantic_private__
                if cls.__dhi_needs_post_init__:
                    if cls.__dhi_private_attrs__:
                        self._init_private_attrs()
                    if cls.__dhi_has_post_init__:
                        self.model_post_init(None)
                return
            # result is list of (field_name, error_msg) tuples
            errors = [ValidationError(f, m) for f, m in result]
            raise ValidationErrors(errors)

        # --- HYBRID PATH: Native for simple fields, Python for nested/complex ---
        compiled = cls.__dhi_compiled_specs__
        nested_specs = cls.__dhi_nested_field_specs__
        if (
            compiled is not None
            and nested_specs
            and not cls.__dhi_has_custom_validators__
        ):
            _setattr = object_setattr

            # Step 1: Native init for simple fields.
            #
            # Always in "ignore" extra mode, whatever the class declares. The
            # compiled specs cover only the natively-compiled fields, so the
            # native step cannot tell this class's own nested fields from
            # genuinely unknown keys — asking it to enforce `forbid` here made
            # it reject a payload that named a nested field. Step 3 below makes
            # that judgement instead, against the complete field set.
            #
            # A refusal here is kept, not raised: the nested fields below are
            # still checked, so one refusal names every failing field whichever
            # half of the class it is in — as the native and the Python
            # constructors do.
            result = _dhi_native.init_model_full(self, kwargs, compiled, 0)
            errors: list[ValidationError]
            if result is None:
                errors = []
                fields_set = self.__pydantic_fields_set__
            else:
                errors = [ValidationError(f, m) for f, m in result]
                # The instance is discarded once the refusal is raised; this
                # set only has to exist for the loop below to record into.
                fields_set = set()

            # Step 2: Handle nested/complex fields in Python (OPTIMIZED)

            for (
                field_name,
                alias,
                required,
                default,
                default_factory,
                validator,
                base_type,
                is_nested_model,
            ) in nested_specs:
                # Get value from kwargs
                if alias and alias in kwargs:
                    value = kwargs[alias]
                    fields_set.add(field_name)
                elif field_name in kwargs:
                    value = kwargs[field_name]
                    fields_set.add(field_name)
                elif not required:
                    if default_factory is not None:
                        _setattr(self, field_name, default_factory())
                    else:
                        _setattr(
                            self,
                            field_name,
                            fresh_default(default)
                            if isinstance(default, (list, dict, set))
                            else default,
                        )
                    continue
                else:
                    errors.append(ValidationError(field_name, "Field required"))
                    continue

                # FAST PATH: Nested model fields - use pre-computed flag
                if is_nested_model:
                    value_type = type(value)
                    if value_type is base_type or (
                        value_type is not dict and isinstance(value, base_type)
                    ):
                        # Already validated, just assign
                        _setattr(self, field_name, value)
                        continue
                    elif value_type is dict:
                        # Convert dict to model directly (bypass validator wrapper)
                        try:
                            _setattr(self, field_name, base_type(**value))
                        except (ValidationError, ValidationErrors) as e:
                            errors.extend(_nested_errors(field_name, e).errors)
                        continue

                try:
                    _setattr(self, field_name, validator(value))
                except ValidationError as e:
                    errors.append(e)
                except ValidationErrors as e:
                    errors.extend(e.errors)

            # Step 3: extra fields, judged against every field the class has —
            # native and nested alike. Step 1 deliberately ran in "ignore" mode
            # because it can only see half of them.
            extra_mode_int = cls.__dhi_extra_mode_int__
            if extra_mode_int:
                extra_keys = kwargs.keys() - cls.__dhi_known_kwarg_keys__
                if extra_keys:
                    if extra_mode_int == 1:  # forbid
                        errors.extend(
                            ValidationError(key, "Extra inputs are not permitted")
                            for key in extra_keys
                        )
                    else:  # allow
                        _setattr(
                            self,
                            "__pydantic_extra__",
                            {key: kwargs[key] for key in extra_keys},
                        )

            if errors:
                raise ValidationErrors(errors)

            if cls.__dhi_needs_post_init__:
                if cls.__dhi_private_attrs__:
                    self._init_private_attrs()
                if cls.__dhi_has_post_init__:
                    self.model_post_init(None)
            return

        # --- STANDARD PATH (fallback for models with custom validators or no native support) ---
        #
        # The instance's dictionary is built here and handed over once the
        # fields validate, as the native init and `Model.from_record` do. Stored
        # attribute by attribute onto the bare instance, the values went into
        # its inline slots, and the first read of `__dict__` afterwards — every
        # native dump reads it — materialised a dictionary from the CLASS's
        # shared keys, taking a reference on that one object per instance on
        # whichever thread dumped it.
        d: dict[str, Any] = {}

        # Get config values
        config = cls.model_config
        extra_mode = get_config_value(config, "extra", "ignore")

        fields_set: set[str] = set()
        extra_data: dict[str, Any] | None = None

        # --- STANDARD PATH ---
        errors: list[ValidationError] = []

        field_validators = cls.__dhi_field_validator_funcs__
        model_validators_before = cls.__dhi_model_validators_before__
        model_validators_after = cls.__dhi_model_validators_after__

        # Run 'before' model validators
        for mv in model_validators_before:
            kwargs = mv(kwargs)

        # Track which kwargs keys we've consumed
        consumed_keys: set[str] = set()

        if not field_validators:
            # Fast path: no field validators (common case)
            for (
                field_name,
                required,
                default,
                default_factory,
                alias,
                validator,
                field_info,
            ) in cls.__dhi_fast_fields__:
                if alias and alias in kwargs:
                    value = kwargs[alias]
                    consumed_keys.add(alias)
                    fields_set.add(field_name)
                elif field_name in kwargs:
                    value = kwargs[field_name]
                    consumed_keys.add(field_name)
                    fields_set.add(field_name)
                elif not required:
                    if default_factory is not None:
                        d[field_name] = default_factory()
                    else:
                        d[field_name] = (
                            fresh_default(default)
                            if isinstance(default, (list, dict, set))
                            else default
                        )
                    continue
                else:
                    errors.append(ValidationError(field_name, "Field required"))
                    continue

                try:
                    d[field_name] = validator(value)
                except ValidationError as e:
                    errors.append(e)
                except ValidationErrors as e:
                    # A nested model's failures, named by their dotted path.
                    errors.extend(e.errors)
        else:
            # Slow path: has field validators
            for (
                field_name,
                required,
                default,
                default_factory,
                alias,
                validator,
                field_info,
            ) in cls.__dhi_fast_fields__:
                if alias and alias in kwargs:
                    value = kwargs[alias]
                    consumed_keys.add(alias)
                    fields_set.add(field_name)
                elif field_name in kwargs:
                    value = kwargs[field_name]
                    consumed_keys.add(field_name)
                    fields_set.add(field_name)
                elif not required:
                    if default_factory is not None:
                        d[field_name] = default_factory()
                    else:
                        d[field_name] = (
                            fresh_default(default)
                            if isinstance(default, (list, dict, set))
                            else default
                        )
                    continue
                else:
                    errors.append(ValidationError(field_name, "Field required"))
                    continue

                try:
                    validated = validator(value)
                    if field_name in field_validators:
                        for fv in field_validators[field_name]:
                            validated = fv(validated)
                    d[field_name] = validated
                except ValidationError as e:
                    errors.append(e)
                except ValidationErrors as e:
                    errors.extend(e.errors)

        # Handle extra fields
        extra_keys = set(kwargs.keys()) - consumed_keys
        if extra_keys:
            if extra_mode == "forbid":
                for key in extra_keys:
                    errors.append(
                        ValidationError(key, "Extra inputs are not permitted")
                    )
            elif extra_mode == "allow":
                extra_data = {k: kwargs[k] for k in extra_keys}
            # 'ignore' mode: do nothing

        if errors:
            raise ValidationErrors(errors)

        d["__pydantic_fields_set__"] = fields_set
        d["__pydantic_extra__"] = extra_data
        d["__pydantic_private__"] = None
        # Handed over by the interpreter's own store where the class guards
        # nothing (see `Model.from_record`), around the guard where it does.
        if cls.__dhi_store_is_objects__:
            self.__dict__ = d
        else:
            object_setattr(self, "__dict__", d)

        # Initialize private attributes
        self._init_private_attrs()

        # Run 'after' model validators
        for mv in model_validators_after:
            mv(self)

        # Call model_post_init hook
        self.model_post_init(None)

    def _init_private_attrs(self) -> None:
        """Initialize private attributes with their defaults."""
        cls = type(self)
        private_attrs = cls.__dhi_private_attrs__
        if not private_attrs:
            return

        private_data: dict[str, Any] = {}
        for attr_name, private_attr in private_attrs.items():
            with contextlib.suppress(ValueError):
                private_data[attr_name] = private_attr.get_default()
        if private_data:
            # dynamic-attr: bypass BaseModel's guarding __setattr__ to store the private-attr container directly
            object_setattr(self, "__pydantic_private__", private_data)

    @property
    def model_fields_set(self) -> set[str]:
        """Set of fields that were explicitly set during initialization."""
        return self.__pydantic_fields_set__

    @property
    def model_extra(self) -> dict[str, Any] | None:
        """Extra fields when model_config extra='allow'."""
        return self.__pydantic_extra__

    def model_post_init(self, __context: Any) -> None:
        """Called after model initialization.

        Override this method to perform additional initialization.
        This matches Pydantic v2's model_post_init hook.

        Args:
            __context: Validation context (currently unused).
        """
        pass

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # Collect field_validator and model_validator decorated methods
        field_validator_funcs: dict[str, list[Callable]] = {}
        model_validators_before: list[Callable] = []
        model_validators_after: list[Callable] = []

        # Check class __dict__ directly to find decorated methods
        # This handles @classmethod, @staticmethod wrapping properly
        for attr_name, raw_attr in cls.__dict__.items():
            if attr_name.startswith("__"):
                continue

            # Check both the raw attribute and unwrapped function for validator markers
            # Decorators may set attrs on either the wrapper or the inner function
            candidates = [raw_attr]
            if isinstance(raw_attr, (classmethod, staticmethod)):
                candidates.append(raw_attr.__func__)

            validator_fields = None
            model_validator_flag = False
            validator_mode = "after"

            for candidate in candidates:
                if hasattr(candidate, "__validator_fields__"):
                    validator_fields = candidate.__validator_fields__
                    # dynamic-attr: __validator_mode__ is stamped onto the user's function by the validator decorators; may be absent
                    validator_mode = getattr(candidate, "__validator_mode__", "after")
                    break
                if hasattr(candidate, "__model_validator__"):
                    model_validator_flag = True
                    # dynamic-attr: __validator_mode__ is stamped onto the user's function by the validator decorators; may be absent
                    validator_mode = getattr(candidate, "__validator_mode__", "after")
                    break

            if validator_fields:
                # dynamic-attr: attr_name is a user-declared validator method name, bound via its descriptor
                bound = getattr(cls, attr_name)
                for field_name in validator_fields:
                    if field_name not in field_validator_funcs:
                        field_validator_funcs[field_name] = []
                    field_validator_funcs[field_name].append(bound)

            if model_validator_flag:
                # dynamic-attr: attr_name is a user-declared validator method name, bound via its descriptor
                bound = getattr(cls, attr_name)
                if validator_mode == "before":
                    model_validators_before.append(bound)
                else:
                    model_validators_after.append(bound)

        # Every construction of this class through the standard path reads these
        # tables and calls what they hold, so they are pinned where they are
        # built, the way the class's other construction tables are: each bound
        # validator is an ordinary object (a method bound to this class) that
        # every constructing thread took a reference on per call. One bound
        # validator called alone measured 3 % of the machine's no-shared-state
        # control at twenty-four threads (`scripts/bench_validated_dump_scaling.py`).
        # Tuples, not lists: the tables are fixed from here on, and a pinned
        # tuple's members are pinned with it.
        pinned_field_validators = {
            name: tuple(funcs) for name, funcs in field_validator_funcs.items()
        }
        immortalize_values(pinned_field_validators)
        cls.__dhi_field_validator_funcs__ = immortal(pinned_field_validators)
        cls.__dhi_model_validators_before__ = immortal(tuple(model_validators_before))
        cls.__dhi_model_validators_after__ = immortal(tuple(model_validators_after))
        has_custom = bool(
            field_validator_funcs or model_validators_before or model_validators_after
        )
        cls.__dhi_has_custom_validators__ = has_custom
        # Update combined ultra-fast flag (single check in __init__)
        cls.__dhi_use_ultra_fast__ = cls.__dhi_full_native__ and not has_custom

    @classmethod
    def model_construct(
        cls: type[_T],
        _fields_set: set[str] | None = None,
        **values: Any,
    ) -> _T:
        """Create a model instance without running validation.

        This is useful when you have pre-validated or trusted data
        and want to skip validation for performance.

        Matches Pydantic v2's model_construct() exactly.

        Args:
            _fields_set: Set of field names to mark as explicitly set.
            **values: Field values to set on the model.

        Returns:
            A new model instance with values set directly.

        Example:
            # Skip validation for trusted data
            user = User.model_construct(name="Alice", age=25)
        """
        obj = object.__new__(cls)
        # Built, then handed over, for the reason the standard ``__init__``
        # path gives: stores onto the bare instance leave a later read of its
        # ``__dict__`` to materialise one from the class's shared keys.
        d: dict[str, Any] = {}

        # Set field values (with defaults for missing fields)
        for field_name, field_data in cls.__dhi_fields__.items():
            if field_name in values:
                d[field_name] = values[field_name]
            else:
                default = field_data["default"]
                default_factory = field_data.get("default_factory")
                if default_factory is not None:
                    d[field_name] = default_factory()
                elif default is not _MISSING:
                    d[field_name] = (
                        fresh_default(default)
                        if isinstance(default, (list, dict, set))
                        else default
                    )
                elif not field_data["required"]:
                    # A lenient database-only column with no declared default
                    # holds None, exactly as the validating constructor gives it.
                    d[field_name] = None

        # Initialize tracking attributes
        d["__pydantic_fields_set__"] = (
            _fields_set if _fields_set is not None else set(values.keys())
        )
        d["__pydantic_extra__"] = None
        d["__pydantic_private__"] = None
        if cls.__dhi_store_is_objects__:
            obj.__dict__ = d
        else:
            object_setattr(obj, "__dict__", d)

        # Initialize private attributes
        obj._init_private_attrs()

        return obj

    @classmethod
    def model_validate(
        cls: type[_T],
        obj: Any,
        *,
        strict: bool | None = None,
        from_attributes: bool = False,
        context: dict[str, Any] | None = None,
    ) -> _T:
        """Validate data and create a model instance.

        Matches Pydantic v2's model_validate() exactly.

        Args:
            obj: Data to validate (dict, object with attributes, or model instance).
            strict: If True, enforce strict validation.
            from_attributes: If True, extract data from object attributes (ORM mode).
            context: Optional validation context.

        Returns:
            Validated model instance.
        """
        return _model_validate(cls, obj, from_attributes)

    @classmethod
    def model_validate_json(
        cls: type[_T],
        json_data: str | bytes,
        *,
        strict: bool | None = None,
        context: dict[str, Any] | None = None,
    ) -> _T:
        """Validate JSON data and create a model instance.

        Matches Pydantic v2's model_validate_json() exactly.

        Args:
            json_data: JSON string or bytes to validate.
            strict: If True, enforce strict validation.
            context: Optional validation context.

        Returns:
            Validated model instance.

        Example:
            user = User.model_validate_json('{"name": "Alice", "age": 25}')
        """
        if isinstance(json_data, bytes):
            json_data = json_data.decode("utf-8")
        data = fast_json_loads(json_data)
        return cls.model_validate(data, strict=strict, context=context)

    # Alias for API consistency with Struct
    from_json = model_validate_json

    @classmethod
    def model_validate_strings(
        cls: type[_T],
        obj: Mapping[str, Any],
        *,
        strict: bool | None = None,
        context: dict[str, Any] | None = None,
    ) -> _T:
        """Validate a mapping with string keys and coerce string values to field types.

        Matches Pydantic v2's model_validate_strings(): all values are expected
        to be strings (e.g., from HTML form data or query parameters) and are
        coerced to the declared field types before validation.

        Coercion rules:
            str → int:   int(value)  (empty string → use default)
            str → float: float(value)
            str → bool:  conf.parse_bool — true/1/on/yes or false/0/off/no/""
                         (case-insensitive); any other text is refused by the
                         field, never read as False
            str → dict:  the JSON object it spells (a mapping field's
                         textarea); other text is refused by the field
                         (empty string → use default)
            str → str:   no change

        Args:
            obj: Mapping with string keys and string values.
            strict: If True, enforce strict validation (no coercion).
            context: Optional validation context.

        Returns:
            Validated model instance.
        """
        return _model_validate_strings(cls, obj, strict)

    def model_dump(
        self,
        *,
        mode: Literal["json", "python"] = "python",
        include: IncEx = None,
        exclude: IncEx = None,
        by_alias: bool = False,
        exclude_unset: bool = False,
        exclude_defaults: bool = False,
        exclude_none: bool = False,
        round_trip: bool = False,
        warnings: bool = True,
        serialize_as_any: bool = False,
    ) -> dict[str, Any]:
        """Convert model to dictionary.

        Matches Pydantic v2's model_dump() exactly.

        Args:
            mode: 'python' returns Python objects, 'json' returns JSON-compatible types.
            include: Fields to include. Can be a set of names or nested dict.
            exclude: Fields to exclude. Can be a set of names or nested dict.
            by_alias: Use field aliases in output keys.
            exclude_unset: Exclude fields that weren't explicitly set.
            exclude_defaults: Exclude fields that equal their default value.
            exclude_none: Exclude fields with None values.
            round_trip: Enable round-trip serialization mode.
            warnings: Whether to emit warnings.
            serialize_as_any: Serialize as Any type.

        Returns:
            Dictionary representation of the model.

        Example:
            user = User(name="Alice", age=25, score=0.0)
            user.model_dump(exclude_defaults=True)  # Excludes score=0.0
        """
        cls = type(self)

        # FAST PATH: Native C dump (handles nested models recursively now).
        #
        # Only when the compiled specs are the WHOLE answer for this class.
        # dump_model_compiled walks those specs and nothing else, so a field
        # the specs do not cover comes back missing and a field the specs cover
        # but the model asked to withhold comes back present — in both cases
        # the caller sees a plausible dict rather than an error.
        # ``__dhi_native_dump_ok__`` holds that judgement, computed once at
        # class creation; the `extra` check is here because extras live on the
        # instance.
        compiled = cls.__dhi_compiled_specs__
        if (
            compiled is not None
            and cls.__dhi_native_dump_ok__
            and not self.__pydantic_extra__
            and mode == "python"
            and not include
            and not exclude
            and not by_alias
            and not exclude_unset
            and not exclude_defaults
            and not exclude_none
        ):
            dumped = _dhi_native.dump_model_compiled(self, compiled)
            # None: the native walk could not answer (nesting past its depth,
            # or a container that holds itself); the Python path below makes
            # the same values at any depth.
            if dumped is not None:
                return dumped

        result: dict[str, Any] = {}
        options = (
            DumpOptions(by_alias, exclude_unset, exclude_defaults, exclude_none)
            if by_alias or exclude_unset or exclude_defaults or exclude_none
            else _NO_DUMP_OPTIONS
        )

        # Convert include/exclude to sets if they're dicts (simplified handling)
        include_set = set(include.keys()) if isinstance(include, dict) else include
        exclude_set = set(exclude.keys()) if isinstance(exclude, dict) else exclude

        instance_dict = self.__dict__
        for field_name in self.__dhi_field_names__:
            # Check exclude
            if exclude_set and field_name in exclude_set:
                continue

            # Check field-level exclude from FieldInfo
            field_info = cls.model_fields.get(field_name)
            if field_info and field_info.exclude:
                continue

            # Check include
            if include_set and field_name not in include_set:
                continue

            # A field the instance holds no value for (``model_construct``
            # without a required field) is left out of the dump, as the native
            # dump and pydantic leave it out: None would be a value nobody set.
            value = instance_dict.get(field_name, _MISSING)
            if value is _MISSING:
                continue

            # Check exclude_unset
            if exclude_unset and field_name not in self.__pydantic_fields_set__:
                continue

            # Check exclude_defaults
            if exclude_defaults:
                field_data = cls.__dhi_fields__.get(field_name, {})
                default = field_data.get("default", _MISSING)
                default_factory = field_data.get("default_factory")
                if (
                    default_factory is None
                    and default is not _MISSING
                    and value == default
                ):
                    continue

            # Check exclude_none
            if exclude_none and value is None:
                continue

            # Determine output key
            output_key = field_name
            if by_alias and field_info:
                # serialization_alias > alias > field_name
                output_key = (
                    field_info.serialization_alias or field_info.alias or field_name
                )

            try:
                value = self._dump_field_value(
                    value,
                    mode,
                    options,
                    cls.__dhi_spelled_key_fields__.get(field_name),
                )
            except ValueError as exc:
                # A value with no JSON form (bytes that are not UTF-8) is
                # refused naming the field it is in — outermost first for a
                # nested model — the text the native model writer raises too.
                raise ValueError(f"{field_name}: {exc}") from None

            result[output_key] = value

        # Include computed fields
        computed_fields = cls.__dhi_computed_fields__
        for comp_name, comp_info in computed_fields.items():
            if exclude_set and comp_name in exclude_set:
                continue
            if include_set and comp_name not in include_set:
                continue

            # dynamic-attr: comp_name is a user-declared computed-field property name, evaluated via its descriptor
            value = getattr(self, comp_name)
            output_key = comp_name
            if by_alias and comp_info.alias:
                output_key = comp_info.alias

            if mode == "json":
                value = self._serialize_for_json(value, None, options)
            else:
                value = _python_form(value, options)

            result[output_key] = value

        # Include extra fields if present
        if self.__pydantic_extra__:
            for key, value in self.__pydantic_extra__.items():
                if exclude_set and key in exclude_set:
                    continue
                if include_set and key not in include_set:
                    continue
                if exclude_none and value is None:
                    continue
                if mode == "json":
                    value = self._serialize_for_json(value, None, options)
                else:
                    value = _python_form(value, options)
                result[key] = value

        return result

    def _dump_field_value(
        self,
        value: Any,
        mode: Literal["json", "python"],
        options: DumpOptions,
        key_type: type | None = None,
    ) -> Any:
        """One field's value as ``model_dump`` returns it.

        In python mode every model in it, at any depth, is its own dump under
        ``options`` and every container around one is a fresh copy
        (``_python_form``); the native python-mode dump
        (``dump_model_compiled``) makes the same values. In the JSON form it is
        ``_serialize_for_json``, which dumps a model at any depth under
        ``options``. ``key_type`` is K when the field is a ``dict[K, V]`` whose
        reader coerces a key's text back to K, so its top-level non-str keys
        take their JSON text in the JSON form instead of being refused."""
        if mode == "json":
            return self._serialize_for_json(value, key_type, options)
        return _python_form(value, options)

    def _serialize_for_json(
        self,
        value: Any,
        key_type: type | None = None,
        options: DumpOptions = _NO_DUMP_OPTIONS,
    ) -> Any:
        """A value's JSON form; see :func:`serialize_for_json`."""
        return serialize_for_json(value, key_type, options)

    def model_dump_json(
        self,
        *,
        indent: int | None = None,
        include: IncEx = None,
        exclude: IncEx = None,
        by_alias: bool = False,
        exclude_unset: bool = False,
        exclude_defaults: bool = False,
        exclude_none: bool = False,
        round_trip: bool = False,
        warnings: bool = True,
        serialize_as_any: bool = False,
    ) -> str:
        """Convert model to JSON string.

        Matches Pydantic v2's model_dump_json() exactly.

        Args:
            indent: Indentation level for pretty printing.
            include: Fields to include.
            exclude: Fields to exclude.
            by_alias: Use field aliases in output keys.
            exclude_unset: Exclude fields that weren't explicitly set.
            exclude_defaults: Exclude fields that equal their default value.
            exclude_none: Exclude fields with None values.
            round_trip: Enable round-trip serialization mode.
            warnings: Whether to emit warnings.
            serialize_as_any: Serialize as Any type.

        Returns:
            JSON string representation of the model.

        The output is compact — no space after ``,`` or ``:`` — which is what
        every other JSON surface in this framework emits and what the native
        writer below produces. An ``indent`` is the one way to ask for
        anything else.

        Non-finite floats come out as the bare ``NaN`` / ``Infinity`` /
        ``-Infinity`` tokens, which ``model_validate_json``, ``json.loads`` and
        the platform's parser read back as the float that went in.
        """
        cls = type(self)

        # FAST PATH: the whole document written in Zig, straight from the
        # instance's __dict__ — no intermediate dict, no second pass over the
        # values. The gate is ``model_dump``'s, plus the two things that are
        # about the JSON step rather than the dump: an ``indent`` asks for a
        # shape the writer does not produce, and the writer answers only the
        # no-arguments question.
        compiled = cls.__dhi_compiled_specs__
        if (
            compiled is not None
            and cls.__dhi_native_dump_ok__
            and not self.__pydantic_extra__
            and indent is None
            and not include
            and not exclude
            and not by_alias
            and not exclude_unset
            and not exclude_defaults
            and not exclude_none
        ):
            written = _dhi_native.dump_model_to_json(self, compiled)
            # None: the native walk could not answer (nesting past its depth);
            # the Python path below writes the same forms at any depth.
            if written is not None:
                return written.decode("utf-8")

        # Dump to a JSON-shaped dict, then serialize.
        data = self.model_dump(
            mode="json",
            include=include,
            exclude=exclude,
            by_alias=by_alias,
            exclude_unset=exclude_unset,
            exclude_defaults=exclude_defaults,
            exclude_none=exclude_none,
        )
        # Compact separators so the two paths above are byte-identical. With an
        # indent the stdlib picks its own, which is what an indent is for.
        separators = None if indent is not None else (",", ":")
        return _stdlib_json.dumps(
            data, indent=indent, separators=separators, ensure_ascii=False
        )

    @classmethod
    def model_json_schema(
        cls,
        *,
        by_alias: bool = True,
        ref_template: str = "#/$defs/{model}",
    ) -> JsonSchemaNode:
        """Generate a JSON Schema document describing this model.

        Nested models are emitted once into `$defs` and referenced by
        `ref_template`; containers become `array`/`object` nodes carrying their
        element schema; unions become `anyOf`. A self-referential or cyclic
        model returns the `{"$ref": ..., "$defs": {...}}` root shape so the
        real schema lives at a stable address instead of recursing forever.

        Args:
            by_alias: Key properties by `FieldInfo.alias` where one is set.
            ref_template: Format string for reference targets; it receives the
                model name as `{model}`.

        Returns:
            The schema document.

        Raises:
            UnresolvedAnnotationError: a field's annotation names a type that
                still does not exist, so the document would be missing a
                property rather than describing the model.
        """
        if cls.__dhi_unresolved_fields__:
            _resolve_now_or_raise(cls)
        definitions: dict[str, JsonSchemaNode] = {}
        referenced: set[str] = set()
        self_name = cls.__name__
        # Reserve our own slot first: a field pointing back at this class then
        # resolves to a $ref rather than re-entering the generator.
        definitions[self_name] = {}

        schema = _model_to_json_schema(
            cls,
            definitions=definitions,
            referenced=referenced,
            ref_template=ref_template,
            by_alias=by_alias,
        )

        if self_name in referenced:
            # Recursive root: park the real schema at the reserved slot and
            # return a reference to it so every $ref (including our own)
            # resolves to one definition.
            definitions[self_name] = schema
            return {
                "$ref": ref_template.format(model=self_name),
                "$defs": definitions,
            }

        del definitions[self_name]
        if definitions:
            schema["$defs"] = definitions
        return schema

    def model_copy(
        self: _T,
        *,
        update: dict[str, Any] | None = None,
        deep: bool = False,
    ) -> _T:
        """Create a copy of the model with optional field updates.

        Matches Pydantic v2's model_copy() exactly.

        Args:
            update: Dictionary of field values to update.
            deep: If True, perform a deep copy.

        Returns:
            A new model instance with copied (and optionally updated) values.

        Example:
            user2 = user.model_copy(update={'name': 'Bob'})
            user3 = user.model_copy(deep=True)
        """
        data = copy.deepcopy(self.model_dump()) if deep else self.model_dump()

        if update:
            data.update(update)

        # Preserve fields_set from original plus any updated fields
        new_fields_set = self.__pydantic_fields_set__.copy()
        if update:
            new_fields_set.update(update.keys())

        # Create new instance
        new_obj = self.__class__.model_construct(_fields_set=new_fields_set, **data)
        return new_obj

    def __setattr__(self, name: str, value: Any) -> None:
        """Set attribute with frozen/validate_assignment support.

        A class reaches this only when it guards something — is frozen, or
        declares a frozen field, or asked for validate-on-assignment. Every
        other class had ``__setattr__`` handed back to ``object`` at class
        creation and never enters here at all; see
        :func:`_install_attr_write_route`.

        What is owed was decided once, when the class was compiled, and is read
        off one pinned record rather than re-derived from the config and field
        tables per write.
        """
        plan = type(self).__dhi_attr_write_plan__
        if plan.model_frozen:
            raise TypeError(
                f"{plan.model_name} is frozen and does not support item assignment"
            )
        guard = plan.guards.get(name)
        if guard is not None:
            if guard.frozen:
                raise TypeError(f"Field '{name}' is frozen and cannot be modified")
            validator = guard.validator
            if validator is not None:
                value = validator(value)
            if guard.track_fields_set and hasattr(self, "__pydantic_fields_set__"):
                self.__pydantic_fields_set__.add(name)

        # dynamic-attr: this IS BaseModel.__setattr__; object.__setattr__ stores the value without re-entering this override
        object_setattr(self, name, value)

    def __delattr__(self, name: str) -> None:
        """Delete attribute (blocked if frozen).

        Reached only on a frozen class, for the same reason as
        ``__setattr__``: a class that refuses nothing hands deletion back to
        ``object`` at class creation.
        """
        plan = type(self).__dhi_attr_write_plan__
        if plan.model_frozen:
            raise TypeError(
                f"{plan.model_name} is frozen and does not support item deletion"
            )
        object.__delattr__(self, name)

    def __repr__(self) -> str:
        """String representation of the model."""
        cls = type(self)
        parts = []
        for name in self.__dhi_field_names__:
            if hasattr(self, name):
                field_info = cls.model_fields.get(name)
                # Check repr flag on FieldInfo
                if field_info and field_info.repr is False:
                    continue
                # dynamic-attr: name is a field name resolved at runtime.
                parts.append(f"{name}={getattr(self, name)!r}")
        return f"{cls.__name__}({', '.join(parts)})"

    def __str__(self) -> str:
        return self.__repr__()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, self.__class__):
            return NotImplemented
        return self.model_dump() == other.model_dump()

    def __hash__(self) -> int:
        # Note: Pydantic raises error if model is mutable, but we allow it
        try:
            return hash(tuple(sorted(self.model_dump().items())))
        except TypeError:
            # Unhashable values in the model
            raise TypeError(f"unhashable type: '{type(self).__name__}'")

    def __iter__(self) -> Iterator[str]:
        """Iterate over field names."""
        return iter(self.__dhi_field_names__)

    def __getitem__(self, key: str) -> Any:
        """Get field value by name (dict-like access)."""
        if key in self.__dhi_field_names__:
            # dynamic-attr: dict-style access by runtime field name.
            return getattr(self, key)
        raise KeyError(key)

    def __contains__(self, key: str) -> bool:
        """Check if field exists."""
        return key in self.__dhi_field_names__

    @classmethod
    def model_rebuild(
        cls,
        *,
        force: bool = False,
        raise_errors: bool = True,
        _parent_namespace_depth: int = 2,
        _types_namespace: dict[str, Any] | None = None,
    ) -> bool | None:
        """Rebuild model schema, resolving forward references.

        Call this after all referenced types are defined so that
        forward-referenced annotations can be resolved.

        Matches Pydantic v2's model_rebuild().

        Args:
            force: Force rebuild even if fields are already resolved.
            raise_errors: If True, raise on resolution failure.
            _parent_namespace_depth: Stack depth to find caller's namespace.
            _types_namespace: Explicit namespace for type resolution.

        Returns:
            True if rebuild succeeded, None if not needed.
        """
        # Skip if already has fields and not forced. __dhi_fields__ is
        # intentionally NOT set on base BaseModel, so it may be missing here.
        # A class with a field still waiting on a name is never "already
        # resolved", whatever it managed to compile — rebuilding it is the
        # whole point of the call the error message tells people to make.
        if (
            not force
            and not cls.__dhi_unresolved_fields__
            # dynamic-attr: __dhi_fields__ is absent on a not-yet-compiled class; presence gates rebuild
            and getattr(cls, "__dhi_fields__", None)
        ):
            return None

        # Build namespace for resolving forward references
        module = sys.modules.get(cls.__module__, None)
        globalns = module.__dict__ if module else {}
        localns = {cls.__name__: cls}

        # Merge caller's frame locals for types defined in the same scope
        try:
            frame = sys._getframe(_parent_namespace_depth)
            localns.update(frame.f_locals)
        except ValueError, AttributeError:
            pass

        # Merge explicit namespace if provided
        if _types_namespace:
            localns.update(_types_namespace)

        try:
            hints = get_type_hints(
                cls, globalns=globalns, localns=localns, include_extras=True
            )
        # blind-except: model_rebuild honors its raise_errors flag — opt-in callers get the hint-resolution failure re-raised; opt-out callers get None so a premature rebuild (types not yet defined) can be retried later.
        except Exception:
            if raise_errors:
                raise
            return None

        # Re-compile fields, validators, and native specs. get_type_hints either
        # resolves every annotation or raises, so reaching here means nothing is
        # outstanding: the class stops waiting and picks up a real __init__.
        _compile_model_fields(cls, hints)
        cls.__dhi_unresolved_fields__ = ()
        if cls in _PENDING_RESOLUTION:
            _PENDING_RESOLUTION.remove(cls)

        # Re-run __init_subclass__ logic to update custom validator flags
        has_custom = cls.__dhi_has_custom_validators__
        cls.__dhi_use_ultra_fast__ = cls.__dhi_full_native__ and not has_custom
        _install_managed_init(cls)

        return True

    @classmethod
    def model_parametrized_name(cls, params: tuple[type[Any], ...]) -> str:
        """Generate parametrized class name for generics.

        Matches Pydantic v2's model_parametrized_name().
        """
        param_names = ", ".join(
            p.__name__ if hasattr(p, "__name__") else str(p) for p in params
        )
        return f"{cls.__name__}[{param_names}]"


# Pin the generic BaseModel.__init__ so the metaclass can recognize it as
# dhi-managed (safe to override) and pin it on classes that don't qualify for
# the specialized fast init. Must run after BaseModel is fully defined.
_GENERIC_INIT = BaseModel.__init__
_GENERIC_INIT._dhi_managed = True

# The two guarding writers, named so a subclass's route can be chosen against
# them: a subclass that still inherits one of these is one this module decided,
# and a subclass that inherits anything else has a writer somebody wrote by
# hand and keeps it. Bound here for the same reason as _GENERIC_INIT — the
# class body has to have finished.
_GUARDED_SETATTR = BaseModel.__setattr__
_GUARDED_DELATTR = BaseModel.__delattr__
immortal(_GUARDED_SETATTR)
immortal(_GUARDED_DELATTR)
pin_class(BaseModel)

__all__ = ["BaseModel", "IncEx", "UnresolvedAnnotationError", "validate_write"]
