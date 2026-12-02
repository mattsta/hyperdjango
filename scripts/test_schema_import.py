"""Building a validating model from a JSON Schema document.

Covers from_json_schema(): properties/required, constraint keywords folded
into Field(), arrays, inline nested objects, local $ref resolution (including
JSON-pointer ~0/~1 unescaping and every conventional definitions block),
enum/const enforcement, the three nullable spellings, remote-$ref refusal,
unresolvable-$ref refusal, $ref cycles terminating with a usable model, and
`allOf` composition — merged where the branches compose, refused where they
genuinely conflict, never silently dropped.

The round trip is the strongest assertion: model_json_schema() ->
from_json_schema() must accept and reject the same inputs as the model the
schema was exported from.
"""

# hyper-test: unit

import warnings
from typing import Annotated

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import (
    BaseModel,
    Field,
    ValidationErrors,
    from_json_schema,
)


def _rejects(model: type[BaseModel], **kwargs: object) -> bool:
    try:
        model(**kwargs)
    except ValidationErrors:
        return True
    return False


def _accepts(model: type[BaseModel], **kwargs: object) -> bool:
    try:
        model(**kwargs)
    except ValidationErrors:
        return False
    return True


def test_scalars_and_required() -> None:
    model = from_json_schema(
        {
            "title": "Person",
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "age": {"type": "integer"},
                "score": {"type": "number"},
                "active": {"type": "boolean"},
                "nickname": {"type": "string"},
            },
            "required": ["name", "age"],
        }
    )
    check("scalars: class name from title", model.__name__ == "Person")
    check("scalars: is a BaseModel subclass", issubclass(model, BaseModel))
    check(
        "scalars: field set",
        set(model.__dhi_field_names__)
        == {"name", "age", "score", "active", "nickname"},
    )
    obj = model(name="a", age=3, score=1.5, active=True)
    check("scalars: constructs", obj.name == "a" and obj.age == 3)
    check("scalars: optional defaults to None", obj.nickname is None)
    check("scalars: missing required rejected", _rejects(model, age=3))
    check("scalars: wrong type rejected", _rejects(model, name="a", age="not an int"))

    explicit = from_json_schema({"type": "object", "properties": {}}, name="Given")
    check("scalars: explicit name wins", explicit.__name__ == "Given")


def test_numeric_constraints() -> None:
    model = from_json_schema(
        {
            "title": "Bounded",
            "type": "object",
            "properties": {
                "inclusive": {"type": "integer", "minimum": 1, "maximum": 10},
                "exclusive": {
                    "type": "integer",
                    "exclusiveMinimum": 0,
                    "exclusiveMaximum": 5,
                },
                "stepped": {"type": "integer", "multipleOf": 3},
            },
            "required": ["inclusive", "exclusive", "stepped"],
        }
    )
    ok = {"inclusive": 5, "exclusive": 2, "stepped": 9}
    check("numeric: in-range accepted", _accepts(model, **ok))
    check("numeric: minimum enforced", _rejects(model, **{**ok, "inclusive": 0}))
    check("numeric: maximum enforced", _rejects(model, **{**ok, "inclusive": 11}))
    check(
        "numeric: exclusiveMinimum enforced", _rejects(model, **{**ok, "exclusive": 0})
    )
    check(
        "numeric: exclusiveMaximum enforced", _rejects(model, **{**ok, "exclusive": 5})
    )
    check("numeric: multipleOf enforced", _rejects(model, **{**ok, "stepped": 7}))
    check(
        "numeric: draft-4 exclusive bool folded",
        _rejects(
            from_json_schema(
                {
                    "type": "object",
                    "properties": {
                        "n": {
                            "type": "integer",
                            "minimum": 1,
                            "exclusiveMinimum": True,
                        }
                    },
                    "required": ["n"],
                }
            ),
            n=1,
        ),
    )


def test_string_and_array_constraints() -> None:
    model = from_json_schema(
        {
            "title": "Shapes",
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "minLength": 2,
                    "maxLength": 4,
                    "pattern": "^[a-z]+$",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 2,
                },
            },
            "required": ["code", "tags"],
        }
    )
    check("strings: valid accepted", _accepts(model, code="abc", tags=["x"]))
    check("strings: minLength enforced", _rejects(model, code="a", tags=["x"]))
    check("strings: maxLength enforced", _rejects(model, code="abcde", tags=["x"]))
    check("strings: pattern enforced", _rejects(model, code="AB", tags=["x"]))
    check("arrays: minItems enforced", _rejects(model, code="abc", tags=[]))
    check(
        "arrays: maxItems enforced", _rejects(model, code="abc", tags=["a", "b", "c"])
    )
    check("arrays: element type enforced", _rejects(model, code="abc", tags=[1, 2]))


def test_nested_object() -> None:
    model = from_json_schema(
        {
            "title": "Order",
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "customer": {
                    "type": "object",
                    "title": "Customer",
                    "properties": {
                        "name": {"type": "string"},
                        "vip": {"type": "boolean"},
                    },
                    "required": ["name"],
                },
            },
            "required": ["id", "customer"],
        }
    )
    nested = model.__dhi_fields__["customer"]["base_type"]
    check("nested: inline object became a model", issubclass(nested, BaseModel))
    check(
        "nested: sub-model fields",
        set(nested.__dhi_field_names__) == {"name", "vip"},
    )
    check("nested: sub-model validates", _rejects(nested, vip=True))


def test_refs() -> None:
    doc = {
        "title": "Root",
        "type": "object",
        "properties": {
            "one": {"$ref": "#/$defs/Inner"},
            "many": {"type": "array", "items": {"$ref": "#/definitions/Legacy"}},
            "component": {"$ref": "#/components/schemas/Comp"},
            "escaped": {"$ref": "#/$defs/a~1b"},
        },
        "required": ["one"],
        "$defs": {
            "Inner": {
                "title": "Inner",
                "type": "object",
                "properties": {"value": {"type": "integer"}},
                "required": ["value"],
            },
            "a/b": {
                "title": "Slashed",
                "type": "object",
                "properties": {"ok": {"type": "boolean"}},
            },
        },
        "definitions": {
            "Legacy": {
                "title": "Legacy",
                "type": "object",
                "properties": {"n": {"type": "integer"}},
            }
        },
        "components": {
            "schemas": {
                "Comp": {
                    "title": "Comp",
                    "type": "object",
                    "properties": {"s": {"type": "string"}},
                }
            }
        },
    }
    model = from_json_schema(doc)
    inner = model.__dhi_fields__["one"]["base_type"]
    check("refs: $defs resolved", inner.__name__ == "Inner")
    check("refs: definitions resolved", model.__dhi_fields__["many"] is not None)
    check(
        "refs: components.schemas resolved",
        "Comp" in str(model.__dhi_fields__["component"]["base_type"]),
    )
    check(
        "refs: JSON-pointer ~1 unescaped to /",
        "Slashed" in str(model.__dhi_fields__["escaped"]["base_type"]),
    )
    check("refs: referenced model validates", _rejects(inner, value="no"))


def test_ref_failures() -> None:
    remote_rejected = False
    try:
        from_json_schema(
            {
                "type": "object",
                "properties": {"x": {"$ref": "https://example.invalid/s.json"}},
                "required": ["x"],
            }
        )
    except ValueError as exc:
        remote_rejected = "remote $ref" in str(exc)
    check("refs: remote $ref refused loudly", remote_rejected)

    dangling_rejected = False
    try:
        from_json_schema(
            {
                "type": "object",
                "properties": {"x": {"$ref": "#/$defs/Nope"}},
                "required": ["x"],
            }
        )
    except ValueError as exc:
        dangling_rejected = "does not resolve" in str(exc)
    check("refs: unresolvable $ref refused", dangling_rejected)

    not_object = False
    try:
        from_json_schema({"type": "string"})
    except ValueError:
        not_object = True
    check("refs: non-object document refused", not_object)


def test_ref_cycle() -> None:
    doc = {
        "$ref": "#/$defs/Node",
        "$defs": {
            "Node": {
                "title": "Node",
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "child": {
                        "anyOf": [{"$ref": "#/$defs/Node"}, {"type": "null"}],
                        "default": None,
                    },
                },
                "required": ["name"],
            }
        },
    }
    model = from_json_schema(doc)
    check("cycle: root $ref resolved to the definition", model.__name__ == "Node")
    check(
        "cycle: self-reference patched to the class itself",
        model.__dhi_fields__["child"]["base_type"] is not dict,
        repr(model.__dhi_fields__["child"]["base_type"]),
    )
    leaf = model(name="leaf")
    parent = model(name="parent", child=leaf)
    check("cycle: recursive instance builds", parent.child.name == "leaf")
    check("cycle: child defaults to None", leaf.child is None)

    mutual = from_json_schema(
        {
            "$ref": "#/$defs/A",
            "$defs": {
                "A": {
                    "title": "A",
                    "type": "object",
                    "properties": {"b": {"$ref": "#/$defs/B"}},
                },
                "B": {
                    "title": "B",
                    "type": "object",
                    "properties": {"a": {"$ref": "#/$defs/A"}},
                },
            },
        }
    )
    check("cycle: mutual recursion terminates", mutual.__name__ == "A")
    b_cls = mutual.__dhi_fields__["b"]["base_type"]
    check("cycle: mutual edge typed", "B" in str(b_cls))


def test_enum_and_const() -> None:
    model = from_json_schema(
        {
            "title": "Choice",
            "type": "object",
            "properties": {
                "color": {"type": "string", "enum": ["red", "green"]},
                "version": {"const": 1},
            },
            "required": ["color", "version"],
        }
    )
    check("enum: allowed value accepted", _accepts(model, color="red", version=1))
    check("enum: disallowed value rejected", _rejects(model, color="blue", version=1))
    check("const: mismatch rejected", _rejects(model, color="red", version=2))
    check(
        "enum: untyped enum infers its member type",
        from_json_schema(
            {
                "type": "object",
                "properties": {"n": {"enum": [1, 2]}},
                "required": ["n"],
            }
        ).__dhi_fields__["n"]["base_type"]
        is int,
    )


def test_nullable_spellings() -> None:
    doc = {
        "title": "Nullable",
        "type": "object",
        "properties": {
            "a": {"type": ["string", "null"]},
            "b": {"anyOf": [{"type": "integer"}, {"type": "null"}]},
            "c": {"type": "string", "nullable": True},
        },
        "required": ["a", "b", "c"],
    }
    model = from_json_schema(doc)
    check("nullable: type list accepts null", _accepts(model, a=None, b=1, c="x"))
    check("nullable: anyOf accepts null", _accepts(model, a="x", b=None, c="x"))
    check("nullable: openapi flag accepts null", _accepts(model, a="x", b=1, c=None))
    check(
        "nullable: still type-checked when present",
        _rejects(model, a="x", b="not an int", c="x"),
    )


def test_untyped_warns() -> None:
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        model = from_json_schema(
            {
                "type": "object",
                "properties": {"mystery": {"type": "quaternion"}},
                "required": ["mystery"],
            }
        )
    check("untyped: unknown type warns", len(caught) == 1, repr(caught))
    check(
        "untyped: falls back to str",
        model.__dhi_fields__["mystery"]["base_type"] is str,
    )

    with warnings.catch_warnings(record=True) as caught2:
        warnings.simplefilter("always")
        from_json_schema(
            {"type": "object", "properties": {"any": {}}, "required": ["any"]}
        )
    check("untyped: typeless schema warns", len(caught2) == 1, repr(caught2))


# ── round trip ─────────────────────────────────────────────────────────────


class Address(BaseModel):
    street: Annotated[str, Field(min_length=1, max_length=40)]
    zip_code: str


class Account(BaseModel):
    name: Annotated[str, Field(min_length=2, max_length=20)]
    age: Annotated[int, Field(ge=0, le=150)]
    step: Annotated[int, Field(multiple_of=5)]
    tags: Annotated[list[str], Field(min_length=1, max_length=3)]
    address: Address
    nickname: str | None = None


_ACCEPTED: tuple[dict[str, object], ...] = (
    {
        "name": "ada",
        "age": 36,
        "step": 10,
        "tags": ["x"],
        "address": {"street": "1 Main", "zip_code": "01234"},
    },
    {
        "name": "grace",
        "age": 0,
        "step": 0,
        "tags": ["a", "b", "c"],
        "address": {"street": "2 Oak", "zip_code": "99999"},
        "nickname": "amazing",
    },
)

_REJECTED: tuple[dict[str, object], ...] = (
    # name too short
    {
        "name": "a",
        "age": 1,
        "step": 5,
        "tags": ["x"],
        "address": {"street": "s", "zip_code": "z"},
    },
    # age out of range
    {
        "name": "ada",
        "age": 200,
        "step": 5,
        "tags": ["x"],
        "address": {"street": "s", "zip_code": "z"},
    },
    # step not a multiple
    {
        "name": "ada",
        "age": 1,
        "step": 7,
        "tags": ["x"],
        "address": {"street": "s", "zip_code": "z"},
    },
    # too many tags
    {
        "name": "ada",
        "age": 1,
        "step": 5,
        "tags": ["a", "b", "c", "d"],
        "address": {"street": "s", "zip_code": "z"},
    },
    # missing required field
    {"name": "ada", "age": 1, "step": 5, "tags": ["x"]},
)


def test_round_trip() -> None:
    schema = Account.model_json_schema()
    imported = from_json_schema(schema)

    check("round trip: name preserved", imported.__name__ == "Account")
    check(
        "round trip: field set identical",
        set(imported.__dhi_field_names__) == set(Account.__dhi_field_names__),
        f"{imported.__dhi_field_names__} vs {Account.__dhi_field_names__}",
    )
    nested = imported.__dhi_fields__["address"]["base_type"]
    check("round trip: nested $ref rebuilt as a model", issubclass(nested, BaseModel))
    check("round trip: nested name preserved", nested.__name__ == "Address")

    for i, payload in enumerate(_ACCEPTED):
        original = _accepts(Account, **payload)
        rebuilt = _accepts(imported, **payload)
        check(
            f"round trip: accepted payload {i} agrees",
            original and rebuilt,
            f"original={original} rebuilt={rebuilt}",
        )

    for i, payload in enumerate(_REJECTED):
        original = _rejects(Account, **payload)
        rebuilt = _rejects(imported, **payload)
        check(
            f"round trip: rejected payload {i} agrees",
            original and rebuilt,
            f"original={original} rebuilt={rebuilt}",
        )

    check(
        "round trip: optional stays optional",
        imported(
            name="ada",
            age=1,
            step=5,
            tags=["x"],
            address={"street": "s", "zip_code": "z"},
        ).nickname
        is None,
    )

    # A second round trip must be a fixed point: exporting the imported model
    # yields the same property and required sets.
    again = imported.model_json_schema()
    check(
        "round trip: property names stable across a second export",
        set(again["properties"]) == set(schema["properties"]),
    )
    check(
        "round trip: required set stable across a second export",
        set(again["required"]) == set(schema["required"]),
    )


def test_all_of_ref_plus_overlay() -> None:
    """The idiom `allOf` exists for: a $ref plus an overlay that adjusts it."""
    doc = {
        "title": "Order",
        "type": "object",
        "properties": {
            "ship_to": {
                "allOf": [
                    {"$ref": "#/$defs/Address"},
                    {"description": "where the parcel goes"},
                ]
            },
            "bill_to": {"allOf": [{"$ref": "#/$defs/Address"}, {"nullable": True}]},
            "code": {"allOf": [{"type": "string", "minLength": 2}, {"maxLength": 4}]},
        },
        "required": ["ship_to", "code"],
        "$defs": {
            "Address": {
                "title": "Address",
                "type": "object",
                "properties": {"city": {"type": "string"}},
                "required": ["city"],
            }
        },
    }
    model = from_json_schema(doc)

    address = model.__dhi_fields__["ship_to"]["base_type"]
    check("allOf: the $ref branch still resolves", address.__name__ == "Address")
    check(
        "allOf: an overlay can make a $ref nullable",
        _accepts(model, ship_to=address(city="Oslo"), bill_to=None, code="abc"),
    )
    check(
        "allOf: bounds from both branches are enforced",
        _accepts(model, ship_to=address(city="Oslo"), code="abc")
        and _rejects(model, ship_to=address(city="Oslo"), code="a")
        and _rejects(model, ship_to=address(city="Oslo"), code="abcde"),
    )


def test_all_of_merges_structure() -> None:
    """Two object branches compose into one field set, bounds tightening."""
    doc = {
        "title": "Composed",
        "allOf": [
            {
                "type": "object",
                "properties": {"id": {"type": "integer", "minimum": 1}},
                "required": ["id"],
            },
            {
                "type": "object",
                "properties": {
                    "id": {"minimum": 10},
                    "label": {"type": "string", "maxLength": 3},
                },
                "required": ["label"],
            },
        ],
    }
    model = from_json_schema(doc)
    check(
        "allOf: properties from every branch are present",
        set(model.__dhi_field_names__) == {"id", "label"},
        str(model.__dhi_field_names__),
    )
    check(
        "allOf: required unions across branches",
        _rejects(model, id=10) and _rejects(model, label="ab"),
    )
    check(
        "allOf: the tighter bound of a shared property wins",
        _accepts(model, id=10, label="ab") and _rejects(model, id=5, label="ab"),
    )
    check(
        "allOf: a constraint only one branch states is kept",
        _rejects(model, id=10, label="abcd"),
    )


def test_all_of_nested_in_a_property() -> None:
    """An `allOf` inside a property, and one nested inside another, both fold."""
    doc = {
        "title": "Nested",
        "type": "object",
        "properties": {
            "inner": {
                "allOf": [
                    {
                        "allOf": [
                            {"type": "object"},
                            {"properties": {"a": {"type": "integer"}}},
                        ]
                    },
                    {"properties": {"b": {"type": "string"}}, "required": ["b"]},
                ]
            }
        },
        "required": ["inner"],
    }
    model = from_json_schema(doc)
    inner = model.__dhi_fields__["inner"]["base_type"]
    check(
        "allOf: a nested block flattens into the property's own schema",
        set(inner.__dhi_field_names__) == {"a", "b"},
        str(inner.__dhi_field_names__),
    )
    check("allOf: the nested required survives", _rejects(inner, a=1))
    check("allOf: the nested types are enforced", _rejects(inner, a="no", b="ok"))


def test_all_of_conflicts_are_refused() -> None:
    """Branches that cannot compose are refused, naming what disagreed."""

    def _refusal(properties: dict[str, object]) -> str:
        try:
            from_json_schema(
                {"type": "object", "properties": properties, "required": ["x"]}
            )
        except ValueError as exc:
            return str(exc)
        return ""

    two_refs = _refusal(
        {"x": {"allOf": [{"$ref": "#/$defs/A"}, {"$ref": "#/$defs/B"}]}}
    )
    check("allOf: two $refs are refused", "$ref" in two_refs, two_refs)
    check("allOf: the refusal names the path", "/allOf/1" in two_refs, two_refs)

    two_patterns = _refusal({"x": {"allOf": [{"pattern": "^a"}, {"pattern": "^b"}]}})
    check("allOf: two patterns are refused", "pattern" in two_patterns, two_patterns)
    check(
        "allOf: the refusal shows both values",
        "'^a'" in two_patterns and "'^b'" in two_patterns,
        two_patterns,
    )

    disjoint_types = _refusal(
        {"x": {"allOf": [{"type": "string"}, {"type": "integer"}]}}
    )
    check(
        "allOf: disjoint types are refused",
        "disjoint types" in disjoint_types,
        disjoint_types,
    )

    disjoint_enums = _refusal({"x": {"allOf": [{"enum": ["a", "b"]}, {"enum": ["c"]}]}})
    check(
        "allOf: disjoint enums are refused",
        "disjoint enums" in disjoint_enums,
        disjoint_enums,
    )

    # An enum overlap is a composition, not a conflict.
    narrowed = from_json_schema(
        {
            "type": "object",
            "properties": {
                "x": {"allOf": [{"enum": ["a", "b", "c"]}, {"enum": ["b", "c"]}]}
            },
            "required": ["x"],
        }
    )
    check(
        "allOf: overlapping enums intersect",
        _accepts(narrowed, x="b") and _rejects(narrowed, x="a"),
    )


def main() -> bool:
    test_scalars_and_required()
    test_numeric_constraints()
    test_string_and_array_constraints()
    test_nested_object()
    test_refs()
    test_ref_failures()
    test_ref_cycle()
    test_enum_and_const()
    test_nullable_spellings()
    test_untyped_warns()
    test_all_of_ref_plus_overlay()
    test_all_of_merges_structure()
    test_all_of_nested_in_a_property()
    test_all_of_conflicts_are_refused()
    test_round_trip()
    return finish()


if __name__ == "__main__":
    run_main(main)
