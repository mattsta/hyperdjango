"""
Standalone serializer layer for HyperDjango APIs.

Defines read/write shapes separate from database models. Supports nested
serialization, computed fields, read-only/write-only fields, and validation
via the FieldInfo system.

Usage:
    from hyperdjango.serializers import Serializer, SerializerField

    class UserSerializer(Serializer):
        id: int = SerializerField(read_only=True)
        username: str = SerializerField(min_length=1, max_length=150)
        email: str = SerializerField(max_length=254)
        password: str = SerializerField(write_only=True, min_length=8)
        full_name: str = SerializerField(read_only=True, source="compute_full_name")

        def compute_full_name(self, obj):
            return f"{obj.get('first_name', '')} {obj.get('last_name', '')}".strip()

    # Serialize (object → dict for API response)
    serializer = UserSerializer(obj=user_dict)
    data = serializer.data  # excludes write_only fields, includes computed

    # Deserialize (input dict → validated data)
    serializer = UserSerializer(input_data=request_json)
    if serializer.is_valid():
        clean = serializer.validated_data  # excludes read_only fields
    else:
        errors = serializer.errors

    # Nested serialization
    class PostSerializer(Serializer):
        id: int = SerializerField(read_only=True)
        title: str = SerializerField(max_length=200)
        author: UserSerializer = SerializerField(read_only=True)

    # Many serialization
    serializer = UserSerializer(obj=list_of_users, many=True)
    data = serializer.data  # list of dicts
"""

import keyword as _keyword
import sys as _sys
from collections.abc import Callable
from dataclasses import dataclass
from types import FunctionType
from typing import Any, ClassVar, TypeForm

from hyperdjango.conf import parse_bool
from hyperdjango.exceptions import HTTPException
from hyperdjango.immortal import immortal, immortalize_values, pin_class
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
lazy from hyperdjango.request import Request

# JSON-compatible value type for serialized data
type JsonValue = (
    str | int | float | bool | None | dict[str, "JsonValue"] | list["JsonValue"]
)
type SerializedData = dict[str, JsonValue]


@dataclass
class SerializerFieldInfo:
    """Metadata for a serializer field."""

    read_only: bool = False
    write_only: bool = False
    required: bool = True
    default: Any = None
    source: str | None = None  # attribute name on source object, or method name
    min_length: int | None = None
    max_length: int | None = None
    min_value: int | float | None = None
    max_value: int | float | None = None
    choices: list | None = None
    label: str | None = None
    help_text: str | None = None
    # Nullability the annotation does not carry — a field declared `str` whose
    # column is NULLable, or one a write path may clear. The generated OpenAPI
    # schema is widened to accept JSON null and the field leaves `required`.
    allow_null: bool = False
    # The model field's own compiled validator, for a field a ModelSerializer
    # derived from a model column. When set, it IS the field's check: the input
    # is held to the model's `Field(...)` declaration — bounds, lengths,
    # pattern, enum membership, control characters — by the same validator the
    # model's constructor and every ORM write run, rather than by a constraint
    # dict re-derived from it. The min/max attributes above stay as the
    # documented projection the OpenAPI generator reads.
    field_validator: Callable[[Any], Any] | None = None

    # Set during metaclass processing
    field_name: str = ""
    field_type: type = str


def SerializerField(
    *,
    read_only: bool = False,
    write_only: bool = False,
    required: bool = True,
    default: Any = None,
    source: str | None = None,
    min_length: int | None = None,
    max_length: int | None = None,
    min_value: int | float | None = None,
    max_value: int | float | None = None,
    choices: list | None = None,
    label: str | None = None,
    help_text: str | None = None,
    allow_null: bool = False,
) -> Any:
    """Create a serializer field descriptor.

    Args:
        read_only: Field appears in output but not accepted in input.
        write_only: Field accepted in input but not in output.
        required: Field must be present in input (ignored for read_only).
        default: Default value when field is missing from input.
        source: Source attribute or method name on the object. Defaults to field name.
        min_length: Minimum string length validation.
        max_length: Maximum string length validation.
        min_value: Minimum numeric value validation.
        max_value: Maximum numeric value validation.
        choices: Allowed values list.
        label: Human-readable label (for OpenAPI).
        help_text: Description text (for OpenAPI).
        allow_null: Value may be JSON null even though the annotation is not
            optional. Widens the documented schema and drops the field from
            the OpenAPI `required` list.
    """
    return SerializerFieldInfo(
        read_only=read_only,
        write_only=write_only,
        required=required,
        default=default,
        source=source,
        min_length=min_length,
        max_length=max_length,
        min_value=min_value,
        max_value=max_value,
        choices=choices,
        label=label,
        help_text=help_text,
        allow_null=allow_null,
    )


_MISSING = immortal(object())

# The mappings a serializer reads a field off by key rather than by attribute:
# a frozendict (PEP 814) is not a dict subclass, and a row handed over as one
# is read like a dict — by attribute it would read every field as missing.
_MAPPINGS: tuple[type, ...] = immortal((dict, frozendict))


def field_errors(errors: dict[str, Any], prefix: str = "") -> dict[str, list[str]]:
    """A serializer's ``errors`` in the unified body's field → messages shape.

    ``Serializer.errors`` holds one message string per field, and a nested
    serializer's (or a ``many=True`` list's) own errors mapping under its
    field (or its index). The platform's error body carries a LIST of messages
    per field, keyed by the field's dotted path — ``address.city``,
    ``items.0.title`` — as the validation engine names a nested model's
    fields, so a client parses one shape whichever layer refused.
    """
    flat: dict[str, list[str]] = {}
    for key, value in errors.items():
        path = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(field_errors(value, f"{path}."))
        elif isinstance(value, str):
            flat[path] = [value]
        else:
            flat[path] = [str(message) for message in value]
    return flat


def _refusal(detail: str, errors: dict[str, Any]) -> HTTPException:
    """The unified 400 for input a serializer refused.

    A refusal is the client's to fix, so it is the 400 that says which fields —
    never an exception the response boundary would answer as a 500, the server
    blaming itself for input the client sent.
    """
    return HTTPException(400, detail, errors=errors)


def _resolve_default(default: Any, context: dict) -> Any:
    """Resolve a field default, invoking callables instead of storing them raw.

    A plain (non-callable) default is returned unchanged. A callable default
    (e.g. ``list``, ``datetime.now``) is invoked to produce a fresh value, so
    the callable OBJECT never leaks into ``validated_data`` (which would then be
    written to the model → 500). A default that declares ``requires_context =
    True`` (e.g. ``CurrentUserDefault``) is passed the serializer context so it
    can read the current request/user.
    """
    if default is None or not callable(default):
        return default
    # A default may opt into context injection by declaring requires_context=True.
    # dynamic-attr: probing an arbitrary user-supplied default object for the context-injection protocol marker — its type is not known here.
    if getattr(default, "requires_context", False):
        return default(context)
    return default()


# ── Serialize plan: per-field getter closures baked at class creation ──
#
# v0.14.0 cached `_compute_method_cache` to remove the per-call MRO walk
# (+62.9% List rps). v0.14.10 takes the next step: instead of CALLING
# `_get_compute_method` and `_get_nested_serializer` per field per object
# (each ~0.5 μs), we precompute a flat list of `(output_field_name, getter)`
# tuples at metaclass time. The getter is a closure that bakes in the
# source path, default value, and optional nested serializer dispatch —
# zero per-call inspection in `_serialize_one`'s hot loop.
#
# Profile evidence: bookstore_api `/api/v1/books/` showed 1.5 million
# `_get_compute_method` + 1.5 million `_get_nested_serializer` calls per
# 15K-request profile (= 100 of each per request, 10 books × 10 fields).
# Eliminating both from the hot path drops List endpoint top-10 self-time
# by ~1080 ms and bumps wall-clock rps by ~10%.


#
# v0.18 takes the last step, and it is about threads rather than about calls.
# A closure reads every value it bakes in through a CELL, and a cell is created
# once with the closure and shared by every thread that calls it: a plan getter
# built as a closure over `source` and `default` puts two shared cell reads in
# front of every field of every row, and a shared cell does not parallelise even
# when the object inside it is immortal. Six fields measured 1.9 M rows/sec and
# 1.37x across twenty-four threads that way; the identical getter compiled with
# its source as a code CONSTANT and its default in a pinned namespace measured
# 9.3 M rows/sec and 6.32x — ninety-five per cent of this machine's control.
# So the three getters a plain field can need are compiled rather than closed
# over, the same way `build_flat_encoder` below compiles a whole-object encoder.
# The nested-serializer variants keep their closures: they call through a module
# global anyway, and a row carrying a nested object is not the shape that runs
# fifty times per response.

#: Marker key placed in every namespace a plan getter is compiled into. It is
#: how ``_pin_getter`` tells a getter's small generated namespace — which it may
#: pin whole — from this module's own globals, which it must not.
_GETTER_NAMESPACE_MARKER = "__hyper_plan_getter_ns__"


def _compile_getter(body: str, namespace: dict[str, Any]) -> Any:
    """Compile a plan getter named ``get`` from ``body`` into ``namespace``.

    The generated text is built from class metadata — a field's source name and
    the literal defaults the class declared — and every value that is not a
    valid literal (an arbitrary default object, a bound method) is passed by
    NAME through the namespace rather than by repr, exactly as the flat encoder
    does it.
    """
    namespace[_GETTER_NAMESPACE_MARKER] = True
    exec(body, namespace)  # noqa: S102 — generated from class metadata, not user input
    return namespace["get"]


def _wrap_nested(value, nested_cls, context):
    """Dispatch a value through a nested serializer if applicable."""
    if value is None or nested_cls is None:
        return value
    if isinstance(value, list):
        return nested_cls(obj=value, many=True, context=context).data
    return nested_cls(obj=value, context=context).data


def _make_method_getter(method, nested_cls):
    """Field source is a serializer method (or get_<source> convention)."""
    if nested_cls is None:
        return _compile_getter(
            "def get(self, obj):\n    return _method(self, obj)\n",
            {"_method": method},
        )

    def get(self, obj):
        return _wrap_nested(method(self, obj), nested_cls, self.context)

    return get


def _make_smart_getter(source, nested_cls, default):
    """Field source is a single attribute on the object (dict or instance).

    The isinstance(obj, _MAPPINGS) check is per-call but cheap (~30 ns) and
    necessary because the same Serializer class can serialize both dicts
    (from db.query) and Model instances (from QuerySet.all()).

    The non-nested getter is COMPILED with the source as a code constant, so
    the field name it reads costs nothing at all on the hot loop instead of a
    shared closure cell per field per row. The generated body is the closure
    that used to be here, line for line.
    """
    if nested_cls is None:
        # dynamic-attr: the generated body reads `obj` by a source name the
        # serializer class configured, which is the same dynamic access the
        # closure it replaces performed — see the module note above codegen.
        return _compile_getter(
            "def get(self, obj):\n"
            "    if isinstance(obj, _mappings):\n"
            f"        return obj.get({source!r}, _default)\n"
            f"    return getattr(obj, {source!r}, _default)\n",
            {"_default": default, "_mappings": _MAPPINGS},
        )

    def get(self, obj):
        if isinstance(obj, _MAPPINGS):
            v = obj.get(source, default)
        else:
            # dynamic-attr: obj is a user-supplied instance; source is a user-configured attribute name
            v = getattr(obj, source, default)
        return _wrap_nested(v, nested_cls, self.context)

    return get


def _make_dotted_getter(source, nested_cls, default):
    """Field source is a dotted path like 'author.name' or 'a.b.c'.

    The non-nested walk is compiled with the split path as a code constant, so
    the tuple it iterates is part of the function's code rather than a cell
    every thread reads. Same walk, same answers.
    """
    parts = tuple(source.split("."))
    if nested_cls is None:
        # dynamic-attr: the generated body walks user-configured path segments
        # on a user-supplied instance, exactly as the closure it replaces did.
        return _compile_getter(
            "def get(self, obj):\n"
            "    current = obj\n"
            f"    for part in {parts!r}:\n"
            "        if current is None:\n"
            "            return _default\n"
            "        if isinstance(current, _mappings):\n"
            "            current = current.get(part)\n"
            "        else:\n"
            "            current = getattr(current, part, None)\n"
            "    return current if current is not None else _default\n",
            {"_default": default, "_mappings": _MAPPINGS},
        )

    def get(self, obj):
        current = obj
        for part in parts:
            if current is None:
                return default
            if isinstance(current, _MAPPINGS):
                current = current.get(part)
            else:
                # dynamic-attr: current is a user-supplied instance; part is a segment of a user-configured dotted source path
                current = getattr(current, part, None)
        v = current if current is not None else default
        return _wrap_nested(v, nested_cls, self.context)

    return get


def _detect_nested_serializer(field_info) -> type | None:
    """Return the nested Serializer subclass for this field, or None."""
    ft = field_info.field_type
    if isinstance(ft, type) and issubclass(ft, Serializer) and ft is not Serializer:
        return ft
    return None


def build_serialize_plan(cls) -> list[tuple[str, Callable]]:
    """Build the per-class serialize plan from current ``_serializer_fields``.

    Called from both ``SerializerMeta.__new__`` (after collecting explicit
    field declarations) and ``ModelSerializerMeta.__new__`` (after
    auto-injecting model fields). Subclass metaclasses that mutate
    ``_serializer_fields`` after their parent metaclass runs MUST call
    this to refresh the plan, otherwise ``_serialize_one`` will skip
    the late-added fields — and then call :func:`pin_serializer_class`, or the
    fresh plan is an ordinary object again and every read of it on every thread
    costs a contended reference count.
    """
    fields = cls._serializer_fields
    compute_cache = cls._compute_method_cache
    typed_fields = getattr(
        cls, "_typed_fields", {}
    )  # dynamic-attr: metaclass-set attr, may be absent on partially-built classes
    relational_fields = getattr(
        cls, "_relational_fields", {}
    )  # dynamic-attr: metaclass-set attr, may be absent on partially-built classes
    plan: list[tuple[str, Callable]] = []
    for field_name, field_info in fields.items():
        if field_info.write_only:
            continue
        source = field_info.source or field_name
        default = field_info.default
        nested_cls = _detect_nested_serializer(field_info)

        method = compute_cache.get(source)
        if method is None:
            method = compute_cache.get(f"get_{source}")

        if method is not None:
            getter = _make_method_getter(method, nested_cls)
        elif "." in source:
            getter = _make_dotted_getter(source, nested_cls, default)
        else:
            getter = _make_smart_getter(source, nested_cls, default)

        # Typed fields transform the value on output via to_representation.
        typed_field = typed_fields.get(field_name)
        if typed_field is not None:
            getter = _make_typed_getter(getter, typed_field)

        # Relational fields with a computed read representation (SlugRelatedField
        # → slug string) wrap the getter too; PrimaryKeyRelatedField opts out
        # (its raw PK passthrough is already correct).
        related_field = relational_fields.get(field_name)
        if related_field is not None and related_field._wire_read_representation:
            getter = _make_related_repr_getter(getter, related_field)

        plan.append((field_name, getter))
    return plan


# ── Flat encoder: whole-object codegen for pure-passthrough serializers ──
#
# `_serialize_one` calls one getter closure per field per object, and each
# smart getter re-runs `isinstance(obj, dict)`. For a serializer class whose
# plan is entirely single-attribute passthrough fields (no method/nested/
# dotted sources), the shape is fully static, so we compile ONE specialized
# encoder at class-creation time. It branches on dict-vs-attribute exactly
# once per object (not once per field) and materializes the whole result dict
# in a single literal — no per-field Python call, no repeated isinstance.
#
# Output is identical to `_serialize_one`: same field order (read fields,
# write_only skipped), same dict `.get(source, default)` / `getattr(obj,
# source, default)` semantics, same `{}` for a None object. Serializers with
# any method/nested/dotted field get `None` here and keep using the plan loop.


def build_flat_encoder(cls):
    """Compile a specialized `(obj) -> dict` encoder, or None if not flat.

    "Flat" = every non-write_only field is a plain single-attribute passthrough
    (no computed/method source, no nested serializer, no dotted path). Rebuilt
    by any metaclass that mutates ``_serializer_fields`` (same contract as
    ``build_serialize_plan``).
    """
    fields = cls._serializer_fields
    compute_cache = cls._compute_method_cache
    # Typed fields transform values on output via to_representation, so the
    # whole-object flat encoder (which emits raw column values) would bypass
    # them — disqualify the serializer and let the plan loop run instead.
    if getattr(
        cls, "_typed_fields", None
    ):  # dynamic-attr: metaclass-set attr, may be absent on partially-built classes
        return None
    # A relational field with a computed read representation (SlugRelatedField)
    # also transforms values on output, so the raw-passthrough flat encoder would
    # bypass it — disqualify and let the plan loop run instead.
    relational_fields = getattr(
        cls, "_relational_fields", {}
    )  # dynamic-attr: metaclass-set attr, may be absent on partially-built classes
    for related_field in relational_fields.values():
        if related_field._wire_read_representation:
            return None
    flat: list[tuple[str, str, Any]] = []
    for field_name, field_info in fields.items():
        if field_info.write_only:
            continue
        source = field_info.source or field_name
        if _detect_nested_serializer(field_info) is not None:
            return None
        if "." in source:
            return None
        if compute_cache.get(source) is not None or (
            compute_cache.get(f"get_{source}") is not None
        ):
            return None
        flat.append((field_name, source, field_info.default))

    if not flat:
        # Nothing to specialize (no readable fields) — let _serialize_one run.
        return None

    # Codegen: one isinstance branch, then a dict literal per branch. Defaults
    # are captured by name (_d0.._dN) in the exec namespace so arbitrary
    # (non-literal) default objects are supported without repr().
    dict_items = ", ".join(
        f"{out!r}: obj.get({src!r}, _d{i})" for i, (out, src, _) in enumerate(flat)
    )
    attr_items = ", ".join(
        f"{out!r}: getattr(obj, {src!r}, _d{i})" for i, (out, src, _) in enumerate(flat)
    )
    # The object branch reads each field as a literal `obj.<name>` — a load
    # the interpreter specialises to the instance's own layout — rather than
    # the `getattr(obj, name, default)` builtin call per field (ten rows of
    # ten fields was a hundred builtin calls per bookstore list request). A
    # row that lacks one of them raises AttributeError, and only then the
    # getattr form answers, defaults included: the result is the same dict.
    # A source that is not an identifier can only be reached through getattr.
    loaded_items = ", ".join(
        f"{out!r}: obj.{src}"
        if src.isidentifier() and not _keyword.iskeyword(src)
        else f"{out!r}: getattr(obj, {src!r}, _d{i})"
        for i, (out, src, _) in enumerate(flat)
    )
    src_lines = (
        "def _flat_encode(obj):\n"
        "    if obj is None:\n"
        "        return {}\n"
        "    if isinstance(obj, _mappings):\n"
        f"        return {{{dict_items}}}\n"
        "    try:\n"
        f"        return {{{loaded_items}}}\n"
        "    except AttributeError:\n"
        f"        return {{{attr_items}}}\n"
    )
    ns: dict[str, Any] = {f"_d{i}": default for i, (_, _, default) in enumerate(flat)}
    ns["_mappings"] = _MAPPINGS
    exec(src_lines, ns)  # noqa: S102 — generated from class metadata, not user input
    # Wrap in staticmethod so `self._flat_encoder` returns the bare function
    # instead of binding `self` as its first argument.
    return staticmethod(ns["_flat_encode"])


def _make_typed_getter(base_getter, typed_field):
    """Wrap a serialize getter so a TypedField's ``to_representation`` runs.

    Typed fields (DateTimeField/UUIDField/DecimalField/...) transform the stored
    value on the way OUT (datetime → ISO string, Decimal → str, …). Without this
    wrapper the serialize plan emitted the raw column value and to_representation
    was never called.
    """

    def get(self, obj):
        return typed_field.to_representation(base_getter(self, obj))

    return get


def _make_related_repr_getter(base_getter, related_field):
    """Wrap a serialize getter so a relational field's read representation runs.

    SlugRelatedField must emit its slug on read, not the raw related object that
    the passthrough getter would produce. Its ``to_representation`` is async (for
    symmetry with ``to_internal_value``), but the read path does no awaiting, so
    the sync serialize plan calls ``represent_read`` here — analogous to
    ``_make_typed_getter`` for TypedFields.
    """

    def get(self, obj):
        return related_field.represent_read(base_getter(self, obj))

    return get


# ── Pinning the plan: why a serialize call touches nothing shared ──────────
#
# `_serialize_one` is the per-row path of every list response, and on the
# free-threaded interpreter its loop was reading six shared objects per call
# that it never needed to: the plan list itself, and one tuple per field. Each
# of those reads is a reference count every thread contends for, and the
# scaling ledger measured the result — a six-field serialize reached 0.60x
# across twenty-four threads against a control that reached 6.00x, and it went
# BACKWARDS as threads were added. The plan design is not the problem; the plan
# being an ordinary object is.
#
# Everything the plan is made of is created while the class is being built and
# read until the process exits, which is precisely the lifetime
# `hyperdjango.immortal` exists for. A serializer CLASS is process-lifetime by
# construction: it is a `class` statement in module text, or a nested
# serializer the ModelSerializer metaclass generates while building one. A
# serializer class built per request would be a bug on its own terms (it would
# rebuild the plan, the compute-method cache and the flat encoder on every
# request), so the set pinned here is bounded by the program's text.
#
# The walk follows a getter into its closure because that is where the rest of
# the per-call reads live: the source string, the default, a dotted path's
# `parts` tuple, a nested serializer class, a compute method, and — for a typed
# or relational field — the getter it wraps, which has a closure of its own.

#: How many getter-wrapping layers the closure walk will follow. A field's
#: getter is wrapped at most twice today (a typed field's `to_representation`
#: and a relational field's read representation over the base getter); the
#: ceiling exists so a cycle introduced by a future wrapper stops here instead
#: of recursing until the interpreter does.
MAX_GETTER_WRAP_DEPTH: int = 8


def _pin_getter(getter: Callable, depth: int) -> None:
    """Pin one plan getter and everything its closure or namespace bakes in."""
    immortal(getter)
    if not isinstance(getter, FunctionType) or depth >= MAX_GETTER_WRAP_DEPTH:
        return
    namespace = getter.__globals__
    if _GETTER_NAMESPACE_MARKER in namespace:
        # A compiled getter: its globals are the small table `_compile_getter`
        # built for it — the default it hands back, or the bound method it
        # calls — and every name in it is read once per field per row. This
        # module's own globals are never pinned this way, which is what the
        # marker distinguishes.
        immortal(namespace)
        immortalize_values(namespace)
        for value in namespace.values():
            if isinstance(value, FunctionType):
                _pin_getter(value, depth + 1)
    for cell in getter.__closure__ or ():
        value = cell.cell_contents
        immortal(value)
        if isinstance(value, tuple):
            # A dotted source's pre-split `parts`, read per call per segment.
            for member in value:
                immortal(member)
        elif isinstance(value, FunctionType):
            # A wrapped base getter: its own closure holds the source and
            # default the wrapper never sees.
            _pin_getter(value, depth + 1)


def pin_serializer_class(cls) -> None:
    """Pin the process-lifetime tables a serialize call reads off ``cls``.

    Called at the END of class creation by every metaclass that builds a
    serialize plan — :class:`SerializerMeta`, and
    ``rest.ModelSerializerMeta`` after it has merged the model's fields in and
    rebuilt the plan. A metaclass that rebuilds the plan later and does not
    call this leaves the new plan ordinary: correct, and back to the reference
    count per read that this exists to remove.

    What is pinned is what `_serialize_one` and `data` touch per call — the
    plan, its tuples, its field names, its getters and their closures, the flat
    encoder and the defaults its generated code loads by name — plus the field,
    compute-method, typed-field and relational-field tables the plan is built
    from, which the validation path reads. All of them are fixed when the class
    statement finishes executing.

    The class ITSELF is pinned too, with its MRO and the constants in its class
    body. Reaching the plan through ``self._serialize_plan`` — which is what
    every ``_serialize_one`` call does — is an instance read that misses and
    falls through to the class, so it walks the same type machinery a serializer
    is otherwise careful never to touch.

    That call also pins the class's DESCRIPTORS and the callables inside them,
    which is how ``data``, ``errors`` and ``validated_data`` — three properties
    a REST response reaches per call — and the staticmethod holding the
    compiled flat encoder stop costing a shared reference count each.
    """
    pin_class(cls)
    plan = cls._serialize_plan
    immortal(plan)
    for entry in plan:
        # The tuple the hot loop unpacks, and the string it writes as a key.
        immortal(entry)
        field_name, getter = entry
        immortal(field_name)
        _pin_getter(getter, 0)

    # `_flat_encoder` is a staticmethod wrapping a function compiled from the
    # class's own metadata; the attribute read returns the function, so both
    # objects are on the path. The function loads its `_dN` defaults out of the
    # namespace it was exec'd into, once per field per object, so that
    # namespace and its values are on the path too.
    stored_encoder = cls.__dict__.get("_flat_encoder")
    if stored_encoder is not None:
        immortal(stored_encoder)
        encoder = cls._flat_encoder
        immortal(encoder)
        immortal(encoder.__globals__)
        immortalize_values(encoder.__globals__)

    for table in (
        cls._serializer_fields,
        cls._compute_method_cache,
        cls._typed_fields,
        cls._relational_fields,
    ):
        immortal(table)
        immortalize_values(table)


def _typed_field_to_info(typed_field, field_name, field_type):
    """Build a SerializerFieldInfo mirror for a TypedField descriptor.

    The TypedField instance itself (kept in ``cls._typed_fields``) does the real
    work via ``to_internal_value``/``to_representation``; this info object only
    carries the read_only/required/default metadata the generic missing-field
    and serialize-plan machinery needs.
    """
    return SerializerFieldInfo(
        field_name=field_name,
        field_type=field_type,
        read_only=typed_field.read_only,
        required=typed_field.required,
        default=typed_field.default,
        # HiddenField carries a server-side value only: it must never appear in
        # output (write_only) and never accept client input (handled in
        # is_valid). ``_is_hidden`` is declared on the TypedField base (default
        # False), so this is a plain attribute read on a known type.
        write_only=typed_field._is_hidden,
    )


def _related_field_to_info(field_name, field_type):
    """Build a SerializerFieldInfo mirror for a relational field descriptor.

    Existence validation runs asynchronously in ``avalidate_relations``; this
    info keeps the field visible to ``is_valid()`` (writable + coerced) and to
    the serialize plan (reads the raw PK, which is the correct representation).
    """
    return SerializerFieldInfo(
        field_name=field_name,
        field_type=field_type,
        read_only=False,
        required=True,
    )


_PRIMITIVE_ANNOTATIONS = frozendict(
    {
        "int": int,
        "float": float,
        "str": str,
        "bool": bool,
        "bytes": bytes,
    }
)


def _resolve_annotation_type(ann: TypeForm[object], owner: type) -> object:
    """Resolve a possibly-stringized annotation (PEP 563 / lazy) to a real type.

    Under ``from __future__ import annotations`` a field annotation arrives as a
    string ('int'); returning it verbatim would defeat identity-based type
    dispatch in ``_coerce``. Resolves primitives directly and other names via the
    owner's module globals; leaves genuinely-unresolvable forward refs as-is.
    """
    if not isinstance(ann, str):
        return ann
    prim = _PRIMITIVE_ANNOTATIONS.get(ann)
    if prim is not None:
        return prim
    module = _sys.modules.get(owner.__module__)
    # dynamic-attr: resolving a PEP-563 annotation NAME (runtime string) against the owner module's namespace
    resolved = getattr(module, ann, None) if module is not None else None
    return resolved if isinstance(resolved, type) else ann


class SerializerMeta(type):
    """Metaclass that collects field definitions from annotations."""

    def __new__(mcs, name, bases, namespace):
        cls = super().__new__(mcs, name, bases, namespace)

        if name == "Serializer":
            cls._serializer_fields = {}
            cls._compute_method_cache = {}
            cls._flat_encoder = None
            cls._typed_fields = {}
            cls._relational_fields = {}
            return cls

        # Collect fields from base classes
        fields = {}
        typed_fields: dict[str, Any] = {}
        relational_fields: dict[str, Any] = {}
        for base in reversed(bases):
            if hasattr(base, "_serializer_fields"):
                fields.update(base._serializer_fields)
            if hasattr(base, "_typed_fields"):
                typed_fields.update(base._typed_fields)
            if hasattr(base, "_relational_fields"):
                relational_fields.update(base._relational_fields)

        # Python 3.14+ uses lazy annotations (PEP 749) — access via property
        # cls.__annotations__ includes inherited, so filter to only own fields
        #
        # annotations-walk: a Serializer class is not a Model. Its annotations
        # ARE its field declarations — there is no _meta behind them to read
        # instead, because this loop is what builds it.
        all_annotations = cls.__annotations__
        parent_annotations = set()
        for base in bases:
            # annotations-walk: same — a base Serializer's own field declarations
            base_annotations = base.__annotations__
            if base_annotations:
                parent_annotations.update(base_annotations)

        for field_name, field_type in all_annotations.items():
            if field_name.startswith("_"):
                continue
            # Skip fields already collected from parent (unless overridden in this class)
            if field_name in parent_annotations and field_name not in cls.__dict__:
                continue

            field_info = cls.__dict__.get(field_name)
            if isinstance(field_info, SerializerFieldInfo):
                field_info.field_name = field_name
                # The annotation is the declared field type; resolve it first:
                # under `from __future__ import annotations` (PEP 563) it arrives
                # as a STRING ('int'), which would defeat `_coerce`'s
                # `field_type is int` identity checks and silently disable type
                # coercion. A non-string annotation passes through unchanged.
                field_info.field_type = _resolve_annotation_type(field_type, cls)
                fields[field_name] = field_info
            elif isinstance(field_info, type) and issubclass(field_info, Serializer):
                # Nested serializer declared as type annotation with class as default
                # e.g., author: UserSerializer = SerializerField(read_only=True)
                # Already handled above
                pass
            # TypedField descriptors (EmailField/DateTimeField/ChoiceField/...)
            # live in rest.py and can't be isinstance-checked here without a
            # dynamic-attr: circular import — probe the marker on this arbitrary user-namespace value.
            elif getattr(field_info, "_is_typed_field", False):
                field_info._field_name = field_name
                typed_fields[field_name] = field_info
                fields[field_name] = _typed_field_to_info(
                    field_info, field_name, field_type
                )
            # Relational descriptors (PrimaryKeyRelatedField/SlugRelatedField) also
            # dynamic-attr: live in rest.py — same marker-probe rationale as the typed-field branch.
            elif getattr(field_info, "_is_related_field", False):
                relational_fields[field_name] = field_info
                fields[field_name] = _related_field_to_info(field_name, field_type)
            else:
                # Plain annotation without SerializerField — create default
                # (resolve PEP 563 string annotations to real types).
                info = SerializerFieldInfo(
                    field_name=field_name,
                    field_type=_resolve_annotation_type(field_type, cls),
                )
                fields[field_name] = info

        cls._serializer_fields = fields
        cls._typed_fields = typed_fields
        cls._relational_fields = relational_fields

        # Pre-compute compute-method lookup table.
        # _get_compute_method() is called once per field per serialize — ~N*M
        # times per list endpoint response. Caching this at class creation
        # eliminates ~14% of per-request time (profile_production_report.md).
        # The cache maps BOTH the exact method name and the get_<name> convention
        # to the bound method, so lookup is a single dict hit.
        compute_cache: dict[str, object] = {}
        for candidate_name in dir(cls):
            if candidate_name.startswith("_"):
                continue
            attr = cls.__dict__.get(candidate_name)
            if attr is None:
                # Walk MRO for inherited methods
                for base in cls.__mro__[1:]:
                    attr = base.__dict__.get(candidate_name)
                    if attr is not None:
                        break
            if attr is not None and callable(attr):
                compute_cache[candidate_name] = attr
        cls._compute_method_cache = compute_cache

        # Pre-compute the serialize plan: a flat list of (field_name, getter)
        # tuples used by _serialize_one. Each getter is a closure that bakes
        # in the source path, default value, and any nested serializer
        # dispatch — eliminating per-field _get_compute_method and
        # _get_nested_serializer calls from the hot path. Subclass
        # metaclasses (e.g. ModelSerializerMeta) that add fields LATER
        # must call build_serialize_plan() again to refresh.
        cls._serialize_plan = build_serialize_plan(cls)
        cls._flat_encoder = build_flat_encoder(cls)
        # A serializer class is process-lifetime, so everything the serialize
        # path reads off it can stop being reference-counted. A metaclass that
        # rebuilds the plan after this one runs pins again afterwards.
        pin_serializer_class(cls)
        return cls


# A metaclass is read by every isinstance/issubclass that answers False
# against a class it made (rule 5; tests/test_metaclasses_pinned.py).
pin_class(SerializerMeta)


class Serializer(metaclass=SerializerMeta):
    """Base serializer for API request/response shaping.

    Supports:
    - Serialization (obj → dict): excludes write_only fields, resolves computed fields
    - Deserialization (input_data → validated_data): excludes read_only, validates constraints
    - Nested serializers: field type is another Serializer subclass
    - Many mode: serialize/deserialize lists of objects
    """

    _serializer_fields: dict[str, SerializerFieldInfo]

    # An input serializer refuses a key it does not declare, naming each one in
    # `errors` (a 400): a client that sends `seats` to an endpoint that does not
    # take it learns so, instead of the key vanishing and the request reporting
    # success for a change it never made. A serializer that deliberately passes
    # arbitrary keys through (a proxy, a free-form metadata bag) opts out with
    # `allow_unknown_fields = True`. A declared read-only field is KNOWN: it is
    # ignored on input, so a client may send back the representation it read.
    allow_unknown_fields: ClassVar[bool] = False

    def __init__(
        self,
        obj: Any = None,
        input_data: SerializedData | None = None,
        many: bool = False,
        partial: bool = False,
        context: dict | None = None,
    ):
        self._obj = obj
        self._input_data = input_data
        self._many = many
        self._partial = partial
        self.context = context or {}
        self._validated_data: SerializedData | None = None
        self._errors: dict[str, str] | None = None
        self._data: Any = None

    # ── Serialization (obj → dict) ───────────────────────────────────

    @property
    def data(self) -> Any:
        """Serialize the object(s) to a dict or list of dicts.

        When the class is a pure single-attribute passthrough, a specialized
        encoder compiled at class-creation time (``_flat_encoder``) replaces
        the per-field getter loop — one dict/attr branch per object instead of
        one isinstance per field. Output is identical to ``_serialize_one``.

        A many-row response runs the plan loop HERE rather than calling
        ``_serialize_one`` per row, and the reason is one read: the plan lives
        on the class, so reaching it through ``self`` misses the instance and
        falls through — which walks the class's MRO and takes the class dict
        value's reference count, once per row. Bound to a local before the loop
        it is one such read per RESPONSE instead of one per row. The body is
        the body of ``_serialize_one``, and the pair is held identical by the
        parity checks in ``scripts/test_class_shape_parity.py``.
        """
        if self._data is not None:
            return self._data

        encoder = self._flat_encoder
        if self._many:
            items = self._obj or []
            if encoder is not None:
                self._data = [encoder(item) for item in items]
            else:
                plan = self._serialize_plan
                self._data = [
                    {name: getter(self, item) for name, getter in plan}
                    if item is not None
                    else {}
                    for item in items
                ]
        elif encoder is not None:
            self._data = encoder(self._obj)
        else:
            self._data = self._serialize_one(self._obj)
        return self._data

    def _serialize_one(self, obj) -> SerializedData:
        """Serialize a single object via the precomputed serialize plan.

        Each entry in `_serialize_plan` is `(output_field_name, getter)`
        where `getter` is a closure baked at class creation. The closure
        already knows the source path, default value, and any nested
        serializer dispatch — no per-field inspection needed in the loop.
        """
        if obj is None:
            return {}
        result = {}
        for field_name, getter in self._serialize_plan:
            result[field_name] = getter(self, obj)
        return result

    def _resolve_dotted(self, obj: Any, source: str, default: Any = None) -> Any:
        """Resolve a dotted source path like 'author.name' on an object."""
        current = obj
        for part in source.split("."):
            if current is None:
                return default
            if isinstance(current, _MAPPINGS):
                current = current.get(part)
            else:
                # dynamic-attr: current is a user-supplied instance; part is a segment of a user-configured dotted source string
                current = getattr(current, part, None)
        return current if current is not None else default

    def _get_attr(self, obj, name):
        """Get attribute from object (dict or object)."""
        if isinstance(obj, _MAPPINGS):
            return obj.get(name)
        # dynamic-attr: obj is a user-provided instance of unknown type; name is a runtime attribute name
        return getattr(obj, name, None)

    def _get_compute_method(self, source: str):
        """Check if source is a method on this serializer.

        Also checks `get_{source}` convention for SerializerMethodField:
            field_name: str = SerializerMethodField()
            def get_field_name(self, obj): ...

        Uses a class-level cache (built in SerializerMeta.__new__) so this
        becomes a single dict lookup per field instead of a full MRO walk.
        Measured impact: 87ms → ~5ms per 500-request profile
        (see logs/profile_production_report.md).
        """
        cache = type(self)._compute_method_cache
        method = cache.get(source)
        if method is None:
            method = cache.get(f"get_{source}")
        if method is None:
            return None
        return lambda obj, m=method: m(self, obj)

    def _get_nested_serializer(self, field_name: str):
        """Check if field type is a Serializer subclass."""
        field_info = self._serializer_fields[field_name]
        ft = field_info.field_type
        if isinstance(ft, type) and issubclass(ft, Serializer) and ft is not Serializer:
            return ft
        return None

    # ── Deserialization (input_data → validated_data) ─────────────────

    def is_valid(self, raise_exception: bool = False) -> bool:
        """Validate input data. Returns True if valid, False if errors.

        Args:
            raise_exception: If True, a refusal raises the unified 400
                (``HTTPException`` carrying the ``errors`` map) instead of
                returning False.
        """
        if self._many:
            return self._validate_many(raise_exception)

        self._errors = {}
        self._validated_data = {}

        if self._input_data is None:
            self._errors["__all__"] = "No input data provided"
            if raise_exception:
                raise _refusal("No input data provided", field_errors(self._errors))
            return False

        for field_name, field_info in self._serializer_fields.items():
            if field_info.read_only:
                continue  # Don't accept read-only in input

            # HiddenField carries a server-side value ONLY. It must ignore client
            # input entirely (so a POSTed {"author_id": <other user>} can never
            # override it — mass-assignment/IDOR) and always stamp its resolved
            # default. A callable default (e.g. CurrentUserDefault) is INVOKED
            # with the context so the server-side value (current user id) is
            # produced, rather than the callable object landing in validated_data.
            typed_field = self._typed_fields.get(field_name)
            if typed_field is not None and typed_field._is_hidden:
                self._validated_data[field_name] = _resolve_default(
                    field_info.default, self.context
                )
                continue

            value = self._input_data.get(field_name, _MISSING)

            # Missing value handling
            if value is _MISSING:
                if self._partial:
                    continue
                if not field_info.required or field_info.default is not None:
                    if field_info.default is not None:
                        # Invoke callable defaults (e.g. list, datetime.now,
                        # context-aware defaults) instead of storing the object.
                        self._validated_data[field_name] = _resolve_default(
                            field_info.default, self.context
                        )
                    continue
                self._errors[field_name] = "This field is required"
                continue

            # Nested serializer validation. A nested field's declared type is a
            # Serializer subclass; its input MUST be an object (dict) or, for a
            # collection, a list of objects. Anything else (scalar, or a bare
            # list where an object is expected) is rejected as a clean field
            # error (→ 400) so unvalidated junk never flows into
            # create()/update().
            nested_cls = self._get_nested_serializer(field_name)
            if nested_cls is not None:
                if isinstance(value, _MAPPINGS):
                    nested = nested_cls(
                        input_data=value,
                        partial=self._partial,
                        context=self.context,
                    )
                elif isinstance(value, list):
                    nested = nested_cls(
                        input_data=value,
                        many=True,
                        partial=self._partial,
                        context=self.context,
                    )
                else:
                    self._errors[field_name] = "Expected an object"
                    continue
                if nested.is_valid():
                    self._validated_data[field_name] = nested.validated_data
                else:
                    self._errors[field_name] = nested.errors
                continue

            # Typed serializer field (EmailField/DateTimeField/ChoiceField/
            # UUIDField/DecimalField/URLField/IPAddressField/...). Dispatch to its
            # to_internal_value so it ACTUALLY validates/coerces the input. Before
            # this the TypedField was inert — the metaclass replaced it with a
            # bare SerializerFieldInfo and to_internal_value was never called, so
            # EmailField accepted "not-an-email", ChoiceField accepted anything,
            # DateTimeField left the raw string, etc. Relational fields are NOT
            # handled here (their to_internal_value is async) — see
            # avalidate_relations().
            typed_field = self._typed_fields.get(field_name)
            if typed_field is not None:
                try:
                    self._validated_data[field_name] = typed_field.to_internal_value(
                        value
                    )
                except (ValueError, TypeError, HTTPException) as exc:
                    self._errors[field_name] = str(exc)
                continue

            # Type coercion
            value = self._coerce(field_name, field_info, value)
            if field_name in self._errors:
                continue

            # A model-backed field is checked by the model field's validator.
            field_validator = field_info.field_validator
            if field_validator is not None:
                try:
                    value = field_validator(value)
                except ValidationError as exc:
                    self._errors[field_name] = exc.message
                    continue
                except ValidationErrors as exc:
                    # A nested model's failures, each under its own dotted
                    # path ("address.city") as the model validator names it.
                    for inner in exc.errors:
                        self._errors[inner.field] = inner.message
                    continue

            # Validate constraints
            self._validate_field(field_name, field_info, value)
            if field_name not in self._errors:
                self._validated_data[field_name] = value

        # Keys the serializer does not declare are refused by name.
        if not type(self).allow_unknown_fields and isinstance(
            self._input_data, _MAPPINGS
        ):
            known = self._serializer_fields
            for key in self._input_data:
                if key not in known:
                    self._errors[str(key)] = "Unknown field"

        # Custom validation
        if not self._errors:
            try:
                self.validate(self._validated_data)
            except ValueError as e:
                self._errors["__all__"] = str(e)

        valid = len(self._errors) == 0
        if not valid and raise_exception:
            raise _refusal("Validation failed", field_errors(self._errors))
        return valid

    def _validate_many(self, raise_exception: bool = False) -> bool:
        """Validate a list of input items (many=True deserialization)."""
        self._errors = {}
        self._validated_data = {}

        if self._input_data is None:
            self._errors["__all__"] = "No input data provided"
            if raise_exception:
                raise _refusal("No input data provided", field_errors(self._errors))
            return False

        if not isinstance(self._input_data, list):
            self._errors["__all__"] = "Expected a list of items"
            if raise_exception:
                raise _refusal("Expected a list of items", field_errors(self._errors))
            return False

        many_errors: dict[str, Any] = {}
        many_validated: list[SerializedData] = []
        has_errors = False

        for i, item in enumerate(self._input_data):
            child = type(self)(
                input_data=item, partial=self._partial, context=self.context
            )
            child._many = False  # validate as single item
            if child.is_valid():
                many_validated.append(child.validated_data)
            else:
                many_errors[str(i)] = child.errors
                has_errors = True

        if has_errors:
            self._errors = many_errors
            if raise_exception:
                raise _refusal("Validation failed", field_errors(many_errors))
            return False

        self._validated_data = many_validated
        return True

    def validate(self, data: SerializedData) -> SerializedData:
        """Override for cross-field validation. Raise ValueError on invalid."""
        return data

    async def avalidate_relations(self) -> bool:
        """Async second phase: validate relational (FK) fields against the DB.

        ``is_valid()`` is synchronous, but relational fields
        (``PrimaryKeyRelatedField``/``SlugRelatedField``) must query the database
        to confirm the referenced row exists — an async operation. The REST
        create/update mixins call this AFTER ``is_valid()`` returns True: it runs
        each relational field's async ``to_internal_value`` over the already-
        coerced value in ``validated_data``, replacing it with the validated
        result (e.g. a slug resolved to a PK) or recording a field error.

        Returns True when no relational error was recorded. A serializer with no
        relational fields returns immediately (the common case), so calling this
        unconditionally after ``is_valid()`` is cheap and safe.
        """
        relational = type(self)._relational_fields
        if not relational or not self._validated_data:
            return not self._errors
        if self._errors is None:
            self._errors = {}
        # Single-object validated_data is a dict; many= yields a list of dicts.
        items = self._validated_data if self._many else [self._validated_data]
        for item in items:
            if not isinstance(item, dict):
                continue
            for field_name, field in relational.items():
                if field_name not in item:
                    continue
                try:
                    item[field_name] = await field.to_internal_value(item[field_name])
                except (ValueError, TypeError, HTTPException) as exc:
                    # A genuine "does not exist"/bad-reference is a field error.
                    # (Unexpected DB/ORM failures are NOT caught here — the field
                    # re-raises them so they surface as a 500, not a silent 400.)
                    self._errors[field_name] = str(exc)
        return not self._errors

    async def save(self, **kwargs: Any) -> Any:
        """Create or update an instance from validated data.

        If self._obj (instance) was passed to the serializer, calls update().
        Otherwise calls create(). Extra kwargs are merged into validated_data.

        Usage:
            serializer = UserSerializer(input_data=data)
            if serializer.is_valid():
                user = await serializer.save(owner_id=request.user["id"])
        """
        if self._validated_data is None:
            raise RuntimeError("Call is_valid() before save()")

        data = dict(self._validated_data)
        data.update(kwargs)

        if self._obj is not None:
            return await self.update(self._obj, data)
        return await self.create(data)

    async def create(self, validated_data: SerializedData) -> Any:
        """Override in subclass to create a new instance."""
        raise NotImplementedError("Subclass must implement create()")

    async def update(self, instance: Any, validated_data: SerializedData) -> Any:
        """Override in subclass to update an existing instance."""
        raise NotImplementedError("Subclass must implement update()")

    @property
    def validated_data(self) -> SerializedData:
        """Get validated data (call is_valid() first)."""
        if self._validated_data is None:
            raise RuntimeError("Call is_valid() before accessing validated_data")
        return self._validated_data

    @property
    def errors(self) -> dict[str, str]:
        """Get validation errors (call is_valid() first)."""
        if self._errors is None:
            raise RuntimeError("Call is_valid() before accessing errors")
        return self._errors

    def _coerce(
        self, field_name: str, field_info: SerializerFieldInfo, value: Any
    ) -> Any:
        """Coerce value to the expected type."""
        ft = field_info.field_type
        if ft is int:
            # bool is an int subclass, so isinstance(True, int) is True — but a
            # bool is NOT a valid int-field value. The native dhi validation path
            # rejects bool-for-int; reject here too rather than storing True as 1.
            if isinstance(value, bool):
                self._errors[field_name] = (
                    f"Expected integer, got {type(value).__name__}"
                )
                return value
            if not isinstance(value, int):
                try:
                    return int(value)
                except ValueError, TypeError:
                    self._errors[field_name] = (
                        f"Expected integer, got {type(value).__name__}"
                    )
                    return value
        if ft is float and not isinstance(value, (int, float)):
            try:
                return float(value)
            except ValueError, TypeError:
                self._errors[field_name] = (
                    f"Expected number, got {type(value).__name__}"
                )
                return value
        if ft is bool and not isinstance(value, bool):
            try:
                return parse_bool(value)
            except ValueError as exc:
                self._errors[field_name] = str(exc)
                return value
        if ft is str and not isinstance(value, str):
            # Do NOT blindly str()-coerce: None → "None", a list/dict → its repr,
            # a bool → "True"/"False" — all silently corrupt the stored value.
            # Reject non-string structured/None/bool input as a field error;
            # numeric scalars (int/float) still coerce to their string form.
            if value is None or isinstance(value, (list, dict, bool)):
                self._errors[field_name] = (
                    f"Expected a string, got {type(value).__name__}"
                )
                return value
            return str(value)
        return value

    def _validate_field(
        self, field_name: str, field_info: SerializerFieldInfo, value: Any
    ):
        """Validate a single field value against constraints."""
        if (
            field_info.min_length is not None
            and isinstance(value, str)
            and len(value) < field_info.min_length
        ):
            self._errors[field_name] = f"Minimum length is {field_info.min_length}"
            return
        if (
            field_info.max_length is not None
            and isinstance(value, str)
            and len(value) > field_info.max_length
        ):
            self._errors[field_name] = f"Maximum length is {field_info.max_length}"
            return
        if (
            field_info.min_value is not None
            and isinstance(value, (int, float))
            and value < field_info.min_value
        ):
            self._errors[field_name] = f"Minimum value is {field_info.min_value}"
            return
        if (
            field_info.max_value is not None
            and isinstance(value, (int, float))
            and value > field_info.max_value
        ):
            self._errors[field_name] = f"Maximum value is {field_info.max_value}"
            return
        if field_info.choices is not None and value not in field_info.choices:
            self._errors[field_name] = f"Must be one of: {field_info.choices}"
            return


#: The detail of a body a serializer refused; ``errors`` names each field.
SERIALIZER_REFUSAL_DETAIL = "Validation failed"


async def read_serializer_body(
    request: Request, serializer_class: type[Serializer], *, partial: bool = False
) -> SerializedData:
    """The request's JSON body, validated by ``serializer_class``.

    The one reader for a handler whose body is a serializer's write shape
    (``@api_input`` documents it; this reads it). A body that is not a JSON
    object is refused before validation — a list or a scalar has no fields
    to report against — and an object that violates the shape is refused
    with one error per field. ``partial`` validates only the fields sent (a
    PATCH-style update), so an empty object is valid and empty.

    Raises:
        HTTPException: 400, with an ``errors`` map whenever the body parsed.
    """
    try:
        raw = await request.json()
    except ValueError:
        raise HTTPException(400, "Request body must be a JSON object") from None
    if not isinstance(raw, dict):
        raise HTTPException(400, "Request body must be a JSON object")
    serializer = serializer_class(input_data=raw, partial=partial)
    if not serializer.is_valid():
        raise HTTPException(400, SERIALIZER_REFUSAL_DETAIL, errors=serializer.errors)
    return serializer.validated_data


# ── PublicIDSerializer ──────────────────────────────────────────────────────


class PublicIDSerializer(Serializer):
    """Base serializer that exposes public_id as 'id' and hides the integer PK.

    Subclass this instead of Serializer for models using PublicIDMixin.
    The integer primary key is never included in serialized output.

    Usage:
        class ArticleSerializer(PublicIDSerializer):
            title: str = SerializerField()
            content: str = SerializerField()

        # Output: {"id": "Xf7RgW3pMc", "title": "Hello", "content": "..."}
        # Integer PK is NOT included

        # Input: {"title": "Hello", "content": "..."}
        # "id" is read-only, not accepted in input
    """

    id: str = SerializerField(source="public_id", read_only=True)
