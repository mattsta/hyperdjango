"""Build a validating model class from a JSON Schema document.

`from_json_schema(doc)` is the inverse of `BaseModel.model_json_schema()`: it
takes a schema document — a shared `*.schema.json`, an OpenAPI
`components.schemas` entry, a response contract published by another service —
and returns a real `BaseModel` subclass. The class is created through the
normal metaclass, so the compiled field specs and the native construction path
come for free; nothing about the resulting model knows it was imported.

Schema keywords become `Field()` constraints wherever our `FieldInfo` already
has the knob, because a declarative constraint compiles into the native
validator. Only `enum` and `const` fall back to a callable validator — a
callable takes the class off the ultra-fast construction path, so it is used
exactly where nothing else can express the check.

Structure handled: `properties`/`required`, `type: array` with `items`,
inline nested objects (built as their own sub-model), local `$ref` into
`$defs` / `definitions` / `components.schemas` with JSON-pointer unescaping,
recursive and mutually recursive references, `allOf` composition, and the three
spellings of "nullable" — `type: ["T", "null"]`, `anyOf: [T, {"type": "null"}]`,
and OpenAPI 3.0's `nullable: true`.

`allOf` is an intersection, so its branches are merged into the object that
carries them before anything else looks at the node: properties union (merging
recursively where two branches name the same one), `required` unions, bounds
tighten to whichever branch is stricter, `type` and `enum` intersect. That
covers the idiom the keyword is nearly always used for — a `$ref` plus an
overlay that adds a description, marks it nullable, or tightens a constraint.
Branches that genuinely conflict (two different `$ref`s, two `pattern`s,
disjoint types) are refused with a message naming the keyword and both values,
because there is no single field they can become.

A remote `$ref` (anything not starting with `#`) is refused rather than
fetched: resolving it would mean a network read at model-build time.
"""

from __future__ import annotations

import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated

from hyperdjango.validation.core.fields import Field
from hyperdjango.validation.core.functional_validators import field_validator
from hyperdjango.validation.core.model import BaseModel
from hyperdjango.validation.core.validator import ValidationError

# A JSON value is recursive by definition; this alias states that shape
# exactly, so enum members, consts and defaults never need a loose annotation.
type JsonValue = (
    str | int | float | bool | None | list[JsonValue] | dict[str, JsonValue]
)

# A parsed reference: the unescaped JSON-pointer segments, root being ().
type Pointer = tuple[str, ...]

# Constraint arguments handed to Field(); every value a schema can supply for
# one of these knobs is a JSON scalar.
type FieldKwargs = dict[str, str | int | float | bool | None]

_SCALAR_TYPES: frozendict[str, type] = frozendict(
    {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": bool,
    }
)

# Where definitions are conventionally kept, by the path leading to them.
_DEFINITION_ROOTS: tuple[tuple[str, ...], ...] = (
    ("$defs",),
    ("definitions",),
    ("components", "schemas"),
)


@dataclass(frozen=True, slots=True)
class SchemaNode:
    """One node of a JSON Schema document, parsed into a closed shape.

    Every keyword this importer understands has its own typed slot, so the
    builder never reaches back into the raw document.
    """

    types: tuple[str, ...] = ()
    ref: str | None = None
    title: str | None = None
    description: str | None = None
    nullable: bool = False
    properties: dict[str, SchemaNode] = field(default_factory=dict)
    required: frozenset[str] = frozenset()
    items: SchemaNode | None = None
    any_of: tuple[SchemaNode, ...] = ()
    enum_values: tuple[JsonValue, ...] | None = None
    minimum: int | float | None = None
    maximum: int | float | None = None
    exclusive_minimum: int | float | None = None
    exclusive_maximum: int | float | None = None
    multiple_of: int | float | None = None
    min_length: int | None = None
    max_length: int | None = None
    min_items: int | None = None
    max_items: int | None = None
    unique_items: bool = False
    pattern: str | None = None
    has_default: bool = False
    default: JsonValue = None

    @property
    def is_null_only(self) -> bool:
        """Whether this node is the `{"type": "null"}` arm of a union."""
        return self.types == ("null",)


@dataclass(frozen=True, slots=True)
class _Resolved:
    """An annotation, or a promise of one once a cyclic model is finished."""

    annotation: type | None = None
    deferred_target: Pointer | None = None
    deferred_in_list: bool = False
    deferred_nullable: bool = False


@dataclass(frozen=True, slots=True)
class _DeferredField:
    """A field whose type is a model still under construction."""

    owner: Pointer
    field_name: str
    target: Pointer
    in_list: bool
    nullable: bool
    kwargs: FieldKwargs


@dataclass(slots=True)
class _ImportContext:
    """State threaded through one `from_json_schema` call."""

    definitions: dict[Pointer, SchemaNode]
    built: dict[Pointer, type[BaseModel]] = field(default_factory=dict)
    in_progress: set[Pointer] = field(default_factory=set)
    deferred: list[_DeferredField] = field(default_factory=list)


# ── parsing ────────────────────────────────────────────────────────────────


def _require_mapping(raw: JsonValue, where: str) -> dict[str, JsonValue]:
    if not isinstance(raw, dict):
        raise ValueError(
            f"{where}: expected a JSON Schema object, got {type(raw).__name__}"
        )
    return raw


def _as_number(value: JsonValue) -> int | float | None:
    """A JSON number, rejecting bool (which is an int in Python, not a bound)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _as_count(value: JsonValue) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _ecma_end_anchors(pattern: str) -> str:
    """``pattern`` with each ``$`` anchor (unescaped, outside a character
    class) as ``\\Z``: ECMA-262's ``$`` (no multiline flag) matches only at the
    very end, Python's also before a final newline."""
    out: list[str] = []
    escaped = in_class = False
    for char in pattern:
        if escaped:
            out.append(char)
            escaped = False
        elif char == "\\":
            out.append(char)
            escaped = True
        elif in_class:
            out.append(char)
            in_class = char != "]"
        elif char == "[":
            out.append(char)
            in_class = True
        elif char == "$":
            out.append(r"\Z")
        else:
            out.append(char)
    return "".join(out)


def _search_pattern(pattern: str) -> str:
    """A JSON Schema ``pattern`` as the engine's ``Field(pattern=)``.

    A schema pattern matches ANYWHERE in the string (ECMA-262 search — ``"b"``
    accepts ``"abc"``); the engine full-matches a field's pattern. Wrapped so
    the imported field accepts exactly what the schema does — an anchored
    ``^…$`` pattern keeps its anchors inside the wrap, its ``$`` read as ECMA
    reads it (the end, not before a final newline)."""
    return rf"(?s:.*?)(?:{_ecma_end_anchors(pattern)})(?s:.*)"


def _as_text(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None


def _parse_types(raw: dict[str, JsonValue]) -> tuple[str, ...]:
    declared = raw.get("type")
    if isinstance(declared, str):
        return (declared,)
    if isinstance(declared, list):
        return tuple(t for t in declared if isinstance(t, str))
    return ()


# `allOf` merge policy, by keyword. `allOf` is an intersection: a value must
# satisfy every branch, so a bound merges to whichever branch states it more
# tightly.
_ALL_OF_TIGHTEN_UP = frozenset({"minimum", "exclusiveMinimum", "minLength", "minItems"})
_ALL_OF_TIGHTEN_DOWN = frozenset(
    {"maximum", "exclusiveMaximum", "maxLength", "maxItems"}
)
# Prose. Two branches describing the same thing differently is not a conflict,
# so the first statement wins rather than raising.
_ALL_OF_PROSE = frozenset({"title", "description"})
# A flag any branch may switch on: `{"$ref": X}, {"nullable": true}` is how a
# document makes a reference nullable, and a uniqueness demand from one branch
# binds the whole.
_ALL_OF_ANY_TRUE = frozenset({"nullable", "uniqueItems"})


def _is_number(value: JsonValue) -> bool:
    """Whether a value is a schema number (a bool is not, despite being an int)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _merge_all_of(doc: dict[str, JsonValue], where: str) -> dict[str, JsonValue]:
    """Fold an `allOf` list into the object that carries it.

    The composition idiom this exists for is a `$ref` plus an overlay —
    ``allOf: [{"$ref": "#/$defs/Address"}, {"nullable": true}]``, or a reference
    tightened by a `maxLength` — which was previously imported as if the whole
    block were absent, silently losing both the reference and the constraint.

    Branches merge left to right and the carrying object's own keywords merge
    last. A branch that is itself composed is flattened first, so nesting is
    just recursion. Merging is per keyword: `properties` merge recursively,
    `required` unions, bounds tighten, `enum` and `type` intersect, and the
    flags in ``_ALL_OF_ANY_TRUE`` are switched on by any branch that sets them.
    Anything else — two different `$ref`s, two `pattern`s, two `default`s —
    cannot be composed into one field, and is refused naming the keyword and
    both values rather than silently keeping one.
    """
    raw_branches = doc.get("allOf")
    if not isinstance(raw_branches, list):
        return doc
    merged: dict[str, JsonValue] = {}
    for index, branch in enumerate(raw_branches):
        branch_where = f"{where}/allOf/{index}"
        branch_doc = _merge_all_of(_require_mapping(branch, branch_where), branch_where)
        merged = _merge_schema_objects(merged, branch_doc, branch_where)
    carrier = {key: value for key, value in doc.items() if key != "allOf"}
    return _merge_schema_objects(merged, carrier, where)


def _merge_schema_objects(
    base: dict[str, JsonValue], overlay: dict[str, JsonValue], where: str
) -> dict[str, JsonValue]:
    """Combine two schema objects under intersection semantics."""
    if not base:
        return dict(overlay)
    merged = dict(base)
    for key, value in overlay.items():
        if key not in merged:
            merged[key] = value
            continue
        existing = merged[key]
        if existing == value:
            continue
        if key == "properties":
            merged[key] = _merge_properties(existing, value, where)
        elif key == "required":
            merged[key] = _merge_required(existing, value)
        elif key == "type":
            merged[key] = _intersect_types(existing, value, where)
        elif key == "enum":
            merged[key] = _intersect_enum(existing, value, where)
        elif key in _ALL_OF_ANY_TRUE:
            merged[key] = existing is True or value is True
        elif key in _ALL_OF_PROSE:
            continue
        elif (key in _ALL_OF_TIGHTEN_UP or key in _ALL_OF_TIGHTEN_DOWN) and (
            _is_number(existing) and _is_number(value)
        ):
            tighten = max if key in _ALL_OF_TIGHTEN_UP else min
            merged[key] = tighten(existing, value)
        else:
            raise ValueError(
                f"{where}: allOf branches disagree on {key!r} "
                f"({existing!r} vs {value!r}); they cannot be composed into one "
                "field, so state the combined schema directly"
            )
    return merged


def _merge_properties(
    base: JsonValue, overlay: JsonValue, where: str
) -> dict[str, JsonValue]:
    """Union two `properties` maps, merging any name they both declare."""
    if not isinstance(base, dict) or not isinstance(overlay, dict):
        raise ValueError(f"{where}: 'properties' must be an object in every branch")
    merged = dict(base)
    for name, node in overlay.items():
        existing = merged.get(name)
        if existing is None:
            merged[name] = node
            continue
        if not isinstance(existing, dict) or not isinstance(node, dict):
            raise ValueError(
                f"{where}: property {name!r} must be an object in every branch"
            )
        merged[name] = _merge_schema_objects(
            existing, node, f"{where}/properties/{name}"
        )
    return merged


def _merge_required(base: JsonValue, overlay: JsonValue) -> list[str]:
    """Union two `required` lists, keeping first-seen order."""
    names: list[str] = []
    for source in (base, overlay):
        if isinstance(source, list):
            for name in source:
                if isinstance(name, str) and name not in names:
                    names.append(name)
    return names


def _intersect_types(base: JsonValue, overlay: JsonValue, where: str) -> list[str]:
    """Intersect two `type` declarations — a value must satisfy both."""
    left = (base,) if isinstance(base, str) else tuple(base or ())
    right = (overlay,) if isinstance(overlay, str) else tuple(overlay or ())
    kept = [t for t in left if t in right]
    if not kept:
        raise ValueError(
            f"{where}: allOf branches declare disjoint types "
            f"({base!r} vs {overlay!r}); no value can satisfy both"
        )
    return kept


def _intersect_enum(base: JsonValue, overlay: JsonValue, where: str) -> list[JsonValue]:
    """Intersect two `enum` lists — a value must be a member of both."""
    if not isinstance(base, list) or not isinstance(overlay, list):
        raise ValueError(f"{where}: 'enum' must be a list in every branch")
    kept = [value for value in base if value in overlay]
    if not kept:
        raise ValueError(
            f"{where}: allOf branches declare disjoint enums "
            f"({base!r} vs {overlay!r}); no value can satisfy both"
        )
    return kept


def _parse_node(raw: JsonValue, where: str) -> SchemaNode:
    """Parse one raw schema object into the closed `SchemaNode` shape."""
    doc = _merge_all_of(_require_mapping(raw, where), where)

    types = _parse_types(doc)

    properties: dict[str, SchemaNode] = {}
    raw_properties = doc.get("properties")
    if isinstance(raw_properties, dict):
        for prop_name, prop_raw in raw_properties.items():
            properties[prop_name] = _parse_node(
                prop_raw, f"{where}/properties/{prop_name}"
            )

    raw_required = doc.get("required")
    required = (
        frozenset(r for r in raw_required if isinstance(r, str))
        if isinstance(raw_required, list)
        else frozenset()
    )

    raw_items = doc.get("items")
    items = (
        _parse_node(raw_items, f"{where}/items")
        if isinstance(raw_items, dict)
        else None
    )

    # oneOf is read as anyOf: for the purpose of picking a Python annotation
    # the difference (exactly-one vs at-least-one) is not expressible anyway.
    raw_any_of = doc.get("anyOf")
    if not isinstance(raw_any_of, list):
        raw_any_of = doc.get("oneOf")
    any_of = (
        tuple(
            _parse_node(arm, f"{where}/anyOf/{i}")
            for i, arm in enumerate(raw_any_of)
            if isinstance(arm, dict)
        )
        if isinstance(raw_any_of, list)
        else ()
    )

    raw_enum = doc.get("enum")
    enum_values: tuple[JsonValue, ...] | None = (
        tuple(raw_enum) if isinstance(raw_enum, list) else None
    )
    if "const" in doc:
        enum_values = (doc["const"],)

    minimum = _as_number(doc.get("minimum"))
    exclusive_minimum = _as_number(doc.get("exclusiveMinimum"))
    maximum = _as_number(doc.get("maximum"))
    exclusive_maximum = _as_number(doc.get("exclusiveMaximum"))
    # Draft-4 spelled an exclusive bound as a boolean modifier on the
    # inclusive one; fold that form into the modern keyword.
    if doc.get("exclusiveMinimum") is True and minimum is not None:
        exclusive_minimum, minimum = minimum, None
    if doc.get("exclusiveMaximum") is True and maximum is not None:
        exclusive_maximum, maximum = maximum, None

    return SchemaNode(
        types=types,
        ref=_as_text(doc.get("$ref")),
        title=_as_text(doc.get("title")),
        description=_as_text(doc.get("description")),
        nullable="null" in types or doc.get("nullable") is True,
        properties=properties,
        required=required,
        items=items,
        any_of=any_of,
        enum_values=enum_values,
        minimum=minimum,
        maximum=maximum,
        exclusive_minimum=exclusive_minimum,
        exclusive_maximum=exclusive_maximum,
        multiple_of=_as_number(doc.get("multipleOf")),
        min_length=_as_count(doc.get("minLength")),
        max_length=_as_count(doc.get("maxLength")),
        min_items=_as_count(doc.get("minItems")),
        max_items=_as_count(doc.get("maxItems")),
        unique_items=doc.get("uniqueItems") is True,
        pattern=_as_text(doc.get("pattern")),
        has_default="default" in doc,
        default=doc.get("default"),
    )


def _unescape_segment(segment: str) -> str:
    """JSON-pointer unescaping: ~1 is '/', ~0 is '~', in that order."""
    return segment.replace("~1", "/").replace("~0", "~")


def _normalize_ref(ref: str) -> Pointer:
    """Turn a local `$ref` into unescaped pointer segments."""
    if not ref.startswith("#"):
        raise ValueError(
            f"remote $ref {ref!r} is not supported: only local references "
            "(#/$defs/..., #/definitions/..., #/components/schemas/...) can be "
            "resolved without fetching another document"
        )
    body = ref[1:].lstrip("/")
    if not body:
        return ()
    return tuple(_unescape_segment(s) for s in body.split("/"))


def _collect_definitions(doc: dict[str, JsonValue]) -> dict[Pointer, SchemaNode]:
    """Parse every definition block the document carries, keyed by pointer."""
    definitions: dict[Pointer, SchemaNode] = {}
    for root in _DEFINITION_ROOTS:
        block: JsonValue = doc
        for key in root:
            if not isinstance(block, dict):
                block = None
                break
            block = block.get(key)
        if not isinstance(block, dict):
            continue
        for def_name, def_raw in block.items():
            pointer = (*root, def_name)
            definitions[pointer] = _parse_node(def_raw, "#/" + "/".join(pointer))
    return definitions


# ── annotation resolution ──────────────────────────────────────────────────


def _pointer_name(pointer: Pointer) -> str:
    return pointer[-1] if pointer else "ImportedModel"


def _enum_annotation(values: tuple[JsonValue, ...]) -> type:
    """Infer the Python type of an enum whose members agree on one."""
    value_types = {type(v) for v in values if v is not None}
    if len(value_types) == 1:
        only = next(iter(value_types))
        if only in (str, int, float, bool):
            return only
    return str


def _make_enum_validator(
    field_name: str, allowed: tuple[JsonValue, ...]
) -> Callable[[JsonValue], JsonValue]:
    """A callable validator enforcing `enum` / `const` membership.

    This is the one constraint the compiled field spec cannot express, so it
    is also the only reason an imported model leaves the ultra-fast path.
    """

    def _validate(value: JsonValue) -> JsonValue:
        if value not in allowed:
            raise ValidationError(
                field_name, f"Value {value!r} is not one of {list(allowed)!r}"
            )
        return value

    return field_validator(field_name)(_validate)


def _union_of(annotations: list[type]) -> type:
    result = annotations[0]
    for extra in annotations[1:]:
        result = result | extra
    return result


def _resolve_annotation(
    node: SchemaNode,
    *,
    ctx: _ImportContext,
    pointer: Pointer,
    name_hint: str,
) -> _Resolved:
    """Pick the Python annotation for one schema node."""
    if node.ref is not None:
        target = _normalize_ref(node.ref)
        if target not in ctx.definitions:
            raise ValueError(f"$ref {node.ref!r} does not resolve inside this document")
        if target in ctx.in_progress:
            # A model that is still being built cannot be named yet; record
            # the edge and patch the annotation once the class exists.
            return _Resolved(deferred_target=target, deferred_nullable=node.nullable)
        sub = _build_model(
            ctx.definitions[target],
            pointer=target,
            ctx=ctx,
            model_name=ctx.definitions[target].title or _pointer_name(target),
        )
        return _Resolved(annotation=sub | None if node.nullable else sub)

    if node.any_of:
        arms = [arm for arm in node.any_of if not arm.is_null_only]
        nullable = node.nullable or len(arms) != len(node.any_of)
        if not arms:
            return _Resolved(annotation=type(None))
        resolved = [
            _resolve_annotation(
                arm, ctx=ctx, pointer=(*pointer, "anyOf", str(i)), name_hint=name_hint
            )
            for i, arm in enumerate(arms)
        ]
        deferred = [r for r in resolved if r.deferred_target is not None]
        if deferred:
            if len(resolved) > 1:
                raise ValueError(
                    f"{name_hint}: a recursive $ref inside a multi-branch union "
                    "cannot be imported"
                )
            only = deferred[0]
            return _Resolved(
                deferred_target=only.deferred_target,
                deferred_in_list=only.deferred_in_list,
                deferred_nullable=nullable or only.deferred_nullable,
            )
        annotation = _union_of([r.annotation for r in resolved])
        return _Resolved(annotation=annotation | None if nullable else annotation)

    concrete = tuple(t for t in node.types if t != "null")

    if "object" in concrete or (not concrete and node.properties):
        if node.properties:
            sub = _build_model(node, pointer=pointer, ctx=ctx, model_name=name_hint)
            return _Resolved(annotation=sub | None if node.nullable else sub)
        return _Resolved(annotation=dict | None if node.nullable else dict)

    if "array" in concrete or (not concrete and node.items is not None):
        if node.items is None:
            return _Resolved(annotation=list | None if node.nullable else list)
        inner = _resolve_annotation(
            node.items,
            ctx=ctx,
            pointer=(*pointer, "items"),
            name_hint=f"{name_hint}Item",
        )
        if inner.deferred_target is not None:
            return _Resolved(
                deferred_target=inner.deferred_target,
                deferred_in_list=True,
                deferred_nullable=node.nullable,
            )
        annotation = list[inner.annotation]
        return _Resolved(annotation=annotation | None if node.nullable else annotation)

    if len(concrete) > 1:
        annotation = _union_of([_SCALAR_TYPES.get(t, str) for t in concrete])
        return _Resolved(annotation=annotation | None if node.nullable else annotation)

    if len(concrete) == 1:
        scalar = _SCALAR_TYPES.get(concrete[0])
        if scalar is None:
            warnings.warn(
                f"{name_hint}: unrecognized schema type {concrete[0]!r}; "
                "importing the field as str",
                stacklevel=2,
            )
            scalar = str
        return _Resolved(annotation=scalar | None if node.nullable else scalar)

    if node.enum_values:
        scalar = _enum_annotation(node.enum_values)
        return _Resolved(annotation=scalar | None if node.nullable else scalar)

    warnings.warn(
        f"{name_hint}: schema declares no type; importing the field as str",
        stacklevel=2,
    )
    return _Resolved(annotation=str | None if node.nullable else str)


def _field_kwargs(node: SchemaNode, *, is_array: bool) -> FieldKwargs:
    """Translate the constraint keywords of one node into Field() arguments."""
    kwargs: FieldKwargs = {}
    if node.minimum is not None:
        kwargs["ge"] = node.minimum
    if node.exclusive_minimum is not None:
        kwargs["gt"] = node.exclusive_minimum
    if node.maximum is not None:
        kwargs["le"] = node.maximum
    if node.exclusive_maximum is not None:
        kwargs["lt"] = node.exclusive_maximum
    if node.multiple_of is not None:
        kwargs["multiple_of"] = node.multiple_of
    if node.pattern is not None:
        kwargs["pattern"] = _search_pattern(node.pattern)
    # One FieldInfo knob covers both spellings: minItems counts elements,
    # minLength counts characters, and which one a document uses depends only
    # on whether the field is an array.
    minimum_count = node.min_items if is_array else node.min_length
    maximum_count = node.max_items if is_array else node.max_length
    if minimum_count is None:
        minimum_count = node.min_length if is_array else node.min_items
    if maximum_count is None:
        maximum_count = node.max_length if is_array else node.max_items
    if minimum_count is not None:
        kwargs["min_length"] = minimum_count
    if maximum_count is not None:
        kwargs["max_length"] = maximum_count
    if node.unique_items:
        kwargs["unique_items"] = True
    if node.title is not None:
        kwargs["title"] = node.title
    if node.description is not None:
        kwargs["description"] = node.description
    return kwargs


# ── class construction ─────────────────────────────────────────────────────


def _build_model(
    node: SchemaNode,
    *,
    pointer: Pointer,
    ctx: _ImportContext,
    model_name: str,
) -> type[BaseModel]:
    """Create (or return the already-created) model class for one node."""
    existing = ctx.built.get(pointer)
    if existing is not None:
        return existing

    ctx.in_progress.add(pointer)

    annotations: dict[str, type] = {}
    namespace: dict[str, object] = {
        "__module__": __name__,
        "__qualname__": model_name,
        "__doc__": node.description
        or f"Model imported from a JSON Schema ({model_name}).",
    }
    local_deferred: list[_DeferredField] = []

    for prop_name, prop_node in node.properties.items():
        prop_pointer = (*pointer, "properties", prop_name)
        name_hint = f"{model_name}{prop_name.title().replace('_', '')}"
        resolved = _resolve_annotation(
            prop_node, ctx=ctx, pointer=prop_pointer, name_hint=name_hint
        )

        required = prop_name in node.required
        is_array = "array" in prop_node.types or prop_node.items is not None
        kwargs = _field_kwargs(prop_node, is_array=is_array)

        if resolved.annotation is None:
            # Placeholder: overwritten by _apply_deferred before this call
            # returns, so it never reaches a caller.
            annotation: type = dict
            local_deferred.append(
                _DeferredField(
                    owner=pointer,
                    field_name=prop_name,
                    target=resolved.deferred_target,
                    in_list=resolved.deferred_in_list,
                    nullable=resolved.deferred_nullable or not required,
                    kwargs=kwargs,
                )
            )
        else:
            annotation = resolved.annotation

        if not required:
            if prop_node.has_default:
                namespace[prop_name] = prop_node.default
            else:
                # No stated default: the field still has to be constructible
                # without it, so it becomes optional and defaults to null.
                namespace[prop_name] = None
                if resolved.annotation is not None:
                    annotation = annotation | None

        if kwargs:
            # Constraints ride on the annotation, not on a class-level
            # default: a FieldInfo used as the default would make the field
            # optional, and a required property must stay required. The
            # Annotated wrapper goes on LAST so the constraint describes the
            # whole optional type rather than only its non-None branch, which
            # is the shape model_json_schema() reads back off the annotation.
            annotation = Annotated[annotation, Field(**kwargs)]

        annotations[prop_name] = annotation

        if prop_node.enum_values is not None:
            namespace[f"_validate_{prop_name}"] = _make_enum_validator(
                prop_name, prop_node.enum_values
            )

    namespace["__annotations__"] = annotations
    cls = type(model_name, (BaseModel,), namespace)

    ctx.in_progress.discard(pointer)
    ctx.built[pointer] = cls
    ctx.deferred.extend(local_deferred)
    return cls


def _apply_deferred(ctx: _ImportContext) -> None:
    """Patch in the annotations that pointed at a model under construction."""
    rebuilt: set[Pointer] = set()
    for edge in ctx.deferred:
        owner = ctx.built[edge.owner]
        target = ctx.built[edge.target]
        annotation: type = list[target] if edge.in_list else target
        if edge.nullable:
            annotation = annotation | None
        if edge.kwargs:
            annotation = Annotated[annotation, Field(**edge.kwargs)]
        owner.__annotations__[edge.field_name] = annotation
        rebuilt.add(edge.owner)
    for owner_pointer in rebuilt:
        ctx.built[owner_pointer].model_rebuild(force=True)


def from_json_schema(
    doc: dict[str, JsonValue], *, name: str | None = None
) -> type[BaseModel]:
    """Build a `BaseModel` subclass from a JSON Schema document.

    Args:
        doc: The parsed schema document. May be an object schema directly, or
            the `{"$ref": ..., "$defs": {...}}` root shape a recursive model
            exports.
        name: Class name for the resulting model. Defaults to the document's
            `title`, then to the referenced definition's name.

    Returns:
        A model class whose construction validates against the schema.

    Raises:
        ValueError: The document is not an object schema, carries a remote
            `$ref`, or contains a reference that does not resolve locally.
    """
    root_doc = _require_mapping(doc, "#")
    definitions = _collect_definitions(root_doc)
    root = _parse_node(root_doc, "#")
    definitions[()] = root

    ctx = _ImportContext(definitions=definitions)

    if root.ref is not None:
        target = _normalize_ref(root.ref)
        if target not in definitions:
            raise ValueError(
                f"root $ref {root.ref!r} does not resolve inside this document"
            )
        target_node = definitions[target]
        cls = _build_model(
            target_node,
            pointer=target,
            ctx=ctx,
            model_name=name or target_node.title or _pointer_name(target),
        )
    else:
        if "object" not in root.types and not root.properties:
            raise ValueError(
                "the document must describe an object to become a model; "
                f"got type {root.types or ('<none>',)}"
            )
        cls = _build_model(
            root,
            pointer=(),
            ctx=ctx,
            model_name=name or root.title or "ImportedModel",
        )

    _apply_deferred(ctx)
    return cls


__all__ = ["JsonValue", "Pointer", "SchemaNode", "from_json_schema"]
