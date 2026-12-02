"""JSON Schema export from BaseModel.model_json_schema().

Covers the structural surface: nested models via $defs/$ref, containers
(list/set/tuple/dict) with element schemas, unions as anyOf, enums and
Literals, scalar formats (datetime/UUID/Decimal), constraint folding from
Annotated + Field(), alias keying, custom ref templates, JSON-serializable
defaults only, and recursion (self-reference and A->B->A cycle) terminating
in the root-$ref shape.

Every hyperdjango ORM Model subclasses this BaseModel, so the last section
asserts a realistic ORM shape (FK int, JSONB dict, enum, Optional) exports a
valid document too.
"""

# hyper-test: unit

from __future__ import annotations

import datetime
import decimal
import enum
import json
import uuid
from typing import Annotated, Literal

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as DBField
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field


class Inner(BaseModel):
    value: int
    label: str = "x"


class Outer(BaseModel):
    name: str
    inner: Inner
    tags: list[str]
    opt: int | None = None


class Node(BaseModel):
    name: str
    child: Node | None = None


class Branch(BaseModel):
    name: str


class Leaf(BaseModel):
    back: Branch | None = None


# Close the A->B->A cycle only once both sides exist: an annotation naming a
# class that is not yet defined would be skipped at class-creation time.
Branch.__annotations__["leaf"] = Leaf | None
Branch.leaf = None
Branch.model_rebuild(force=True)


class Color(enum.Enum):
    RED = "red"
    GREEN = "green"


class Priority(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Containers(BaseModel):
    mapping: dict[str, int]
    unique: set[str]
    pair: tuple[int, str]
    homogeneous: tuple[int, ...]
    bare: list
    nested_models: list[Inner]


class Scalars(BaseModel):
    when: datetime.datetime
    day: datetime.date
    clock: datetime.time
    span: datetime.timedelta
    ident: uuid.UUID
    amount: decimal.Decimal
    blob: bytes
    flag: bool
    ratio: float


class Constrained(BaseModel):
    age: Annotated[int, Field(ge=1, le=10)]
    code: Annotated[str, Field(min_length=2, max_length=8, pattern="^[a-z]+$")]
    items: Annotated[list[int], Field(min_length=1, max_length=4)]
    step: Annotated[int, Field(multiple_of=5)]


class Aliased(BaseModel):
    internal: Annotated[str, Field(alias="external", description="doc", title="T")]


class Defaults(BaseModel):
    plain: int = 7
    listy: list[str] = Field(default_factory=list)
    nothing: str | None = None


class Choices(BaseModel):
    color: Color
    level: Priority
    mode: Literal["a", "b"]


# ── realistic ORM shape ────────────────────────────────────────────────────


class ArticleStatus(enum.Enum):
    DRAFT = "draft"
    PUBLISHED = "published"


class SchemaAuthor(TimestampMixin):
    id: int = DBField(primary_key=True, auto=True)
    name: str = DBField(max_length=100)

    class Meta:
        table = "schema_export_author"


class SchemaArticle(TimestampMixin):
    id: int = DBField(primary_key=True, auto=True)
    author_id: int = DBField(foreign_key=SchemaAuthor, on_delete="CASCADE")
    title: str = DBField(max_length=200)
    status: ArticleStatus = DBField(default=ArticleStatus.DRAFT)
    metrics: dict[str, int] = DBField(default_factory=dict)
    subtitle: str | None = DBField(default=None)

    class Meta:
        table = "schema_export_article"


def _prop(schema: dict[str, object], name: str) -> dict[str, object]:
    return schema["properties"][name]


def test_flat() -> None:
    s = Inner.model_json_schema()
    check("flat: title", s["title"] == "Inner")
    check("flat: type", s["type"] == "object")
    check("flat: int property", _prop(s, "value") == {"type": "integer"})
    check(
        "flat: defaulted property",
        _prop(s, "label") == {"type": "string", "default": "x"},
    )
    check("flat: required", s["required"] == ["value"])
    check("flat: no $defs when nothing nested", "$defs" not in s)


def test_nested() -> None:
    s = Outer.model_json_schema()
    check("nested: $ref emitted", _prop(s, "inner") == {"$ref": "#/$defs/Inner"})
    check("nested: $defs present", "Inner" in s["$defs"])
    check("nested: $defs holds real schema", s["$defs"]["Inner"]["type"] == "object")
    check(
        "nested: $defs inner properties",
        set(s["$defs"]["Inner"]["properties"]) == {"value", "label"},
    )
    check(
        "nested: list of scalars",
        _prop(s, "tags") == {"type": "array", "items": {"type": "string"}},
    )
    opt = _prop(s, "opt")
    check(
        "nested: optional is anyOf",
        opt["anyOf"] == [{"type": "integer"}, {"type": "null"}],
        repr(opt),
    )
    check("nested: optional default", opt["default"] is None)
    check("nested: required list", s["required"] == ["name", "inner", "tags"])
    check("nested: whole doc is JSON-serializable", json.dumps(s) != "")


def test_list_of_models() -> None:
    s = Containers.model_json_schema()
    check(
        "containers: list[Model] items $ref",
        _prop(s, "nested_models")
        == {
            "type": "array",
            "items": {"$ref": "#/$defs/Inner"},
        },
    )
    check(
        "containers: dict additionalProperties",
        _prop(s, "mapping")
        == {
            "type": "object",
            "additionalProperties": {"type": "integer"},
        },
    )
    check(
        "containers: set is unique array",
        _prop(s, "unique")
        == {
            "type": "array",
            "items": {"type": "string"},
            "uniqueItems": True,
        },
    )
    pair = _prop(s, "pair")
    check(
        "containers: fixed tuple uses prefixItems",
        pair["prefixItems"] == [{"type": "integer"}, {"type": "string"}],
        repr(pair),
    )
    check(
        "containers: fixed tuple is length-pinned",
        pair["minItems"] == 2 and pair["maxItems"] == 2,
    )
    check(
        "containers: variadic tuple is homogeneous array",
        _prop(s, "homogeneous") == {"type": "array", "items": {"type": "integer"}},
    )
    check("containers: bare list has no items", _prop(s, "bare") == {"type": "array"})


def test_scalars() -> None:
    s = Scalars.model_json_schema()
    check(
        "scalars: datetime",
        _prop(s, "when") == {"type": "string", "format": "date-time"},
    )
    check("scalars: date", _prop(s, "day") == {"type": "string", "format": "date"})
    check("scalars: time", _prop(s, "clock") == {"type": "string", "format": "time"})
    check(
        "scalars: timedelta",
        _prop(s, "span") == {"type": "string", "format": "duration"},
    )
    check("scalars: uuid", _prop(s, "ident") == {"type": "string", "format": "uuid"})
    check(
        "scalars: decimal",
        _prop(s, "amount") == {"type": "string", "format": "decimal"},
    )
    check("scalars: bytes", _prop(s, "blob") == {"type": "string", "format": "binary"})
    check("scalars: bool is not integer", _prop(s, "flag") == {"type": "boolean"})
    check("scalars: float", _prop(s, "ratio") == {"type": "number"})


def test_constraints() -> None:
    s = Constrained.model_json_schema()
    age = _prop(s, "age")
    check("constraints: ge -> minimum", age["minimum"] == 1)
    check("constraints: le -> maximum", age["maximum"] == 10)
    code = _prop(s, "code")
    check("constraints: minLength", code["minLength"] == 2)
    check("constraints: maxLength", code["maxLength"] == 8)
    check("constraints: pattern", code["pattern"] == "^[a-z]+$")
    items = _prop(s, "items")
    check(
        "constraints: length on array becomes minItems",
        items["minItems"] == 1 and items["maxItems"] == 4,
        repr(items),
    )
    check(
        "constraints: array keeps its items schema",
        items["items"] == {"type": "integer"},
    )
    check("constraints: multipleOf", _prop(s, "step")["multipleOf"] == 5)


def test_alias_and_ref_template() -> None:
    s = Aliased.model_json_schema()
    check("alias: by_alias=True keys by alias", "external" in s["properties"])
    check("alias: required uses alias", s["required"] == ["external"])
    check("alias: title carried", _prop(s, "external")["title"] == "T")
    check("alias: description carried", _prop(s, "external")["description"] == "doc")

    s2 = Aliased.model_json_schema(by_alias=False)
    check("alias: by_alias=False keys by field name", "internal" in s2["properties"])

    s3 = Outer.model_json_schema(ref_template="#/components/schemas/{model}")
    check(
        "ref_template: honored",
        _prop(s3, "inner") == {"$ref": "#/components/schemas/Inner"},
    )


def test_defaults() -> None:
    s = Defaults.model_json_schema()
    check("defaults: plain value emitted", _prop(s, "plain")["default"] == 7)
    check(
        "defaults: factory is not emitted as a callable",
        "default" not in _prop(s, "listy"),
        repr(_prop(s, "listy")),
    )
    check("defaults: None emitted", _prop(s, "nothing")["default"] is None)
    check("defaults: nothing required", s["required"] == [])
    check("defaults: document stays JSON-serializable", json.dumps(s) != "")


def test_enums_and_literals() -> None:
    s = Choices.model_json_schema()
    color = _prop(s, "color")
    check("enum: values are the member values", color["enum"] == ["red", "green"])
    check("enum: typed as string", color["type"] == "string")
    check("enum: titled", color["title"] == "Color")
    check("enum: int enum typed as integer", _prop(s, "level")["type"] == "integer")
    check("enum: int enum values", _prop(s, "level")["enum"] == [1, 2])
    mode = _prop(s, "mode")
    check("literal: enum values", mode["enum"] == ["a", "b"])
    check("literal: typed as string", mode["type"] == "string")


def test_recursion() -> None:
    s = Node.model_json_schema()
    check("recursion: root is a $ref", s.get("$ref") == "#/$defs/Node")
    check("recursion: $defs carries the real schema", "Node" in s["$defs"])
    defn = s["$defs"]["Node"]
    check("recursion: definition is an object", defn["type"] == "object")
    child = defn["properties"]["child"]
    check(
        "recursion: self-reference resolves to the definition",
        child["anyOf"] == [{"$ref": "#/$defs/Node"}, {"type": "null"}],
        repr(child),
    )
    check("recursion: serializable", json.dumps(s) != "")

    c = Branch.model_json_schema()
    check("cycle: terminates and defines both sides", "Leaf" in c["$defs"])
    check("cycle: root reference", c.get("$ref") == "#/$defs/Branch")
    check(
        "cycle: back-edge is a $ref",
        c["$defs"]["Leaf"]["properties"]["back"]["anyOf"][0]
        == {"$ref": "#/$defs/Branch"},
    )


def test_orm_model() -> None:
    s = SchemaArticle.model_json_schema()
    check("orm: object schema", s["type"] == "object")
    check("orm: FK column is an integer", _prop(s, "author_id")["type"] == "integer")
    check("orm: title is a string", _prop(s, "title")["type"] == "string")
    check(
        "orm: JSONB dict is an object with typed values",
        _prop(s, "metrics")["type"] == "object"
        and _prop(s, "metrics")["additionalProperties"] == {"type": "integer"},
        repr(_prop(s, "metrics")),
    )
    check(
        "orm: enum column enumerates its values",
        _prop(s, "status")["enum"] == ["draft", "published"],
        repr(_prop(s, "status")),
    )
    subtitle = _prop(s, "subtitle")
    check(
        "orm: optional column is anyOf with null",
        subtitle["anyOf"] == [{"type": "string"}, {"type": "null"}],
        repr(subtitle),
    )
    check(
        "orm: timestamp columns exported",
        "created_at" in s["properties"] and "updated_at" in s["properties"],
    )
    check(
        "orm: enum default is not smuggled into the document",
        "default" not in _prop(s, "status"),
        repr(_prop(s, "status")),
    )
    check("orm: whole document is JSON-serializable", json.dumps(s) != "")


def main() -> bool:
    test_flat()
    test_nested()
    test_list_of_models()
    test_scalars()
    test_constraints()
    test_alias_and_ref_template()
    test_defaults()
    test_enums_and_literals()
    test_recursion()
    test_orm_model()
    return finish()


if __name__ == "__main__":
    run_main(main)
