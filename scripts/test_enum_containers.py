"""A container's elements are read by their declared type, in every engine.

A scalar field of an enum, a Decimal, a datetime, a UUID or a model was coerced
by its validator, but the same type one level down was not: the item loop knew
int, float, str, bool and models in a list/set/frozenset, and nothing else, and
a tuple's items and a dict's values were never looked at. So a request body
declaring ``types: list[ContentType]`` accepted ``["zz"]``, and ``["article"]``
stayed a list of strings that no member compares equal to — the handler's
``ContentType.ARTICLE in body.types`` was False for exactly the value the
caller meant. ``dict[str, Decimal]`` kept its values as the JSON strings they
arrived as, ``tuple[UUID, ...]`` its items as text, and an ORM row holding a
JSONB ``dict[str, Status]`` hydrated as a mapping of strings. A set or
frozenset field refused every list, which is the only form a set's JSON dump
has, so a model with one could not read back its own JSON.

Every element now gets the rule its type has as a field, recursively, through
one container coercer that both the Python validator and the native init (as a
type-code 16 carrier, so the class stays on the ultra-fast path) call; a set or
frozenset reads a list or tuple as its elements, in both engines; an ORM row
reads a stored container back through the same coercer.

The proof is agreement and outcome: for every container shape, a Hypothesis
property drives valid and invalid wire values through the per-field Python
validator, native construction, the native batch validator and the native
one-pass JSON reader, and requires one answer from all four — the same members
with the same types, or the same error text. Round trips (``model_dump`` back
through the constructor, ``model_dump_json`` back through
``model_validate_json``) give back members, and a JSONB row written and read
back through the ORM holds members and Decimals.

# hyper-test: db_isolated
"""

import asyncio
import datetime
import decimal
import enum
import json
import uuid
from types import GenericAlias, UnionType

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango import _hyperdjango_native as native
from hyperdjango.database import Database, set_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field as OrmField
from hyperdjango.models import Model, create_table_for_model
from hyperdjango.testkit import (
    check,
    finish,
    isolated_database_url,
    run_main,
    run_property,
)
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.batch import validate_model_batch
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

DB_URL = isolated_database_url()


class Status(enum.Enum):
    DRAFT = "draft"
    LIVE = "live"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 2


class Inner(BaseModel):
    x: int


type Wire = (
    str | int | float | bool | None | list[Wire] | dict[str, Wire] | tuple[Wire, ...]
)
type Annotation = type | GenericAlias | UnionType

_META = type(BaseModel)


def _box(name: str, annotation: Annotation) -> type[BaseModel]:
    """A model class with one field ``v`` of ``annotation``."""
    return _META(
        f"Box_{name}",
        (BaseModel,),
        {
            "__module__": __name__,
            "__qualname__": f"Box_{name}",
            "__annotations__": {"v": annotation},
        },
    )


# ── Element strategies: the element's wire form, valid or not ───────────────

_JUNK = st.one_of(st.text(max_size=4), st.integers(-3, 3), st.none(), st.booleans())
_STATUS = st.one_of(st.sampled_from(["draft", "live"]), _JUNK)
_LEVEL = st.one_of(st.sampled_from([1, 2]), _JUNK)
_DECIMAL = st.one_of(
    st.decimals(allow_nan=False, allow_infinity=False, places=2).map(str), _JUNK
)
_DATETIME = st.one_of(
    st.datetimes(timezones=st.just(datetime.UTC)).map(lambda d: d.isoformat()),
    _JUNK,
)
_UUID = st.one_of(st.uuids().map(str), _JUNK)
_INNER = st.one_of(
    st.fixed_dictionaries({"x": st.one_of(st.integers(-5, 5), st.text(max_size=2))}),
    _JUNK,
)


def _list(items: st.SearchStrategy[Wire]) -> st.SearchStrategy[Wire]:
    return st.one_of(st.lists(items, max_size=4), _JUNK)


def _dict(items: st.SearchStrategy[Wire]) -> st.SearchStrategy[Wire]:
    return st.one_of(st.dictionaries(st.text(max_size=3), items, max_size=3), _JUNK)


# (name, annotation, value strategy). Sets take hashable elements only: a list
# of mappings cannot be a set in any engine, and says nothing about elements.
SHAPES: tuple[tuple[str, Annotation, st.SearchStrategy[Wire]], ...] = (
    ("list_status", list[Status], _list(_STATUS)),
    ("tuple_status", tuple[Status, ...], _list(_STATUS)),
    ("pair", tuple[Status, Level], _list(st.one_of(_STATUS, _LEVEL))),
    ("set_status", set[Status], _list(_STATUS)),
    ("frozenset_level", frozenset[Level], _list(_LEVEL)),
    ("dict_status", dict[str, Status], _dict(_STATUS)),
    ("opt_list_status", list[Status] | None, st.one_of(st.none(), _list(_STATUS))),
    ("list_opt_status", list[Status | None], _list(st.one_of(st.none(), _STATUS))),
    ("list_list_status", list[list[Status]], _list(_list(_STATUS))),
    ("dict_list_level", dict[str, list[Level]], _dict(_list(_LEVEL))),
    ("list_decimal", list[decimal.Decimal], _list(_DECIMAL)),
    ("dict_decimal", dict[str, decimal.Decimal], _dict(_DECIMAL)),
    ("list_datetime", list[datetime.datetime], _list(_DATETIME)),
    ("set_uuid", set[uuid.UUID], _list(_UUID)),
    ("tuple_uuid", tuple[uuid.UUID, ...], _list(_UUID)),
    ("dict_inner", dict[str, Inner], _dict(_INNER)),
    ("tuple_inner", tuple[Inner, ...], _list(_INNER)),
    ("set_str", set[str], _list(st.one_of(st.text(max_size=3), st.integers()))),
    ("dict_int", dict[str, int], _dict(st.one_of(st.integers(), st.text(max_size=2)))),
)

BOXES: dict[str, type[BaseModel]] = {name: _box(name, ann) for name, ann, _ in SHAPES}


# ── The four engines ────────────────────────────────────────────────────────

type Outcome = tuple[str, str]


def _describe(value: object) -> str:
    """A comparable rendering: element types included, set order removed."""
    if isinstance(value, (set, frozenset)):
        inner = sorted(_describe(v) for v in value)
        return f"{type(value).__name__}{{{', '.join(inner)}}}"
    if isinstance(value, (list, tuple)):
        inner = [_describe(v) for v in value]
        return f"{type(value).__name__}[{', '.join(inner)}]"
    if isinstance(value, dict):
        inner = [f"{k!r}:{_describe(v)}" for k, v in value.items()]
        return "{" + ", ".join(inner) + "}"
    if isinstance(value, BaseModel):
        return f"{type(value).__name__}({value.model_dump()!r})"
    return f"{type(value).__name__}:{value!r}"


# A refusal is compared by its first failing field AND its message: a nested
# model's failure is keyed by its dotted path ("v.0.x") in every engine.


def python_engine(box: type[BaseModel], value: Wire) -> Outcome:
    try:
        return ("ok", _describe(box.__dhi_validators__["v"](value)))
    except ValidationError as exc:
        return ("err", f"{exc.field}: {exc.message}")
    except ValidationErrors as exc:
        first = exc.errors[0]
        return ("err", f"{first.field}: {first.message}")


def native_engine(box: type[BaseModel], value: Wire) -> Outcome:
    try:
        return ("ok", _describe(box(v=value).v))
    except ValidationErrors as exc:
        first = exc.errors[0]
        return ("err", f"{first.field}: {first.message}")


def batch_engine(box: type[BaseModel], value: Wire) -> Outcome | None:
    """The batch validator answers accept/refuse only; None when it accepts."""
    result = validate_model_batch([{"v": value}], box)[0]
    return None if result is None else ("err", f"{result[0][0]}: {result[0][1]}")


def json_engine(box: type[BaseModel], value: Wire) -> Outcome:
    instance = object.__new__(box)
    errors = native.json_loads_model(
        json.dumps({"v": value}).encode(), instance, box.__dhi_compiled_specs__, 0
    )
    if errors is not None:
        return ("err", f"{errors[0][0]}: {errors[0][1]}")
    return ("ok", _describe(instance.v))


def _json_text(value: Wire) -> bool:
    """Whether a wire value is exactly what JSON would hand the reader back:
    no tuple (JSON has only arrays), no lone surrogate."""
    if isinstance(value, tuple):
        return False
    if isinstance(value, str):
        return not any("\ud800" <= ch <= "\udfff" for ch in value)
    if isinstance(value, list):
        return all(_json_text(v) for v in value)
    if isinstance(value, dict):
        return all(_json_text(k) and _json_text(v) for k, v in value.items())
    return True


def _agreement_property(name: str, strategy: st.SearchStrategy[Wire]):
    box = BOXES[name]

    @settings(max_examples=60)
    @given(strategy)
    def prop(value: Wire) -> None:
        py = python_engine(box, value)
        nat = native_engine(box, value)
        assert py == nat, f"{name} {value!r}: python {py} vs native {nat}"
        batch = batch_engine(box, value)
        assert (batch is None) == (py[0] == "ok"), f"{name} {value!r}: batch {batch}"
        if batch is not None:
            assert batch == py, f"{name} {value!r}: batch {batch} vs python {py}"
        if _json_text(value):
            js = json_engine(box, value)
            assert js == py, f"{name} {value!r}: json {js} vs python {py}"

    prop.__name__ = f"engines agree on {name}"
    return prop


def test_every_engine_agrees() -> None:
    print("\n── one answer from every engine ──")
    for name, _annotation, strategy in SHAPES:
        run_property(_agreement_property(name, strategy))


def test_the_classes_stay_on_the_fast_path() -> None:
    print("\n── eligibility ──")
    for name, box in BOXES.items():
        check(
            f"{name} constructs natively",
            box.__dhi_use_ultra_fast__,
            f"hybrid fields: {[s[0] for s in (box.__dhi_nested_field_specs__ or ())]}",
        )


# ── What a caller gets ──────────────────────────────────────────────────────


class Search(BaseModel):
    """The request body that surfaced the gap."""

    types: list[Status] = []
    levels: dict[str, Level] = {}
    tags: set[Status] = set()
    amounts: tuple[decimal.Decimal, ...] = ()


def test_members_not_strings() -> None:
    print("\n── members, not strings ──")
    body = Search.model_validate({"types": ["draft", "live"]})
    check(
        "a list of enum values is a list of members",
        body.types == [Status.DRAFT, Status.LIVE]
        and all(type(t) is Status for t in body.types),
        repr(body.types),
    )
    check("so membership holds", Status.LIVE in body.types)
    try:
        Search.model_validate({"types": ["zz"]})
        refused = ""
    except ValidationErrors as exc:
        refused = f"{exc.errors[0].field}: {exc.errors[0].message}"
    check(
        "an unknown value is refused with its position",
        refused == "types: Item 0: Invalid Status value: 'zz'",
        refused,
    )
    levels = Search(levels={"a": 2}).levels
    check(
        "a dict's values are members",
        levels == {"a": Level.HIGH} and type(levels["a"]) is Level,
        repr(levels),
    )
    check(
        "a set reads its JSON array",
        Search(tags=["draft"]).tags == {Status.DRAFT},
        repr(Search(tags=["draft"]).tags),
    )
    amounts = Search(amounts=["1.50"]).amounts
    check(
        "a tuple's Decimal items are Decimals",
        amounts == (decimal.Decimal("1.50"),) and type(amounts[0]) is decimal.Decimal,
        repr(amounts),
    )


def test_round_trips() -> None:
    print("\n── round trips ──")
    original = Search(
        types=[Status.LIVE],
        levels={"k": Level.LOW},
        tags={Status.DRAFT},
        amounts=(decimal.Decimal("2.25"),),
    )
    text = original.model_dump_json()
    check(
        "the JSON form spells members as their values",
        json.loads(text)
        == {
            "types": ["live"],
            "levels": {"k": 1},
            "tags": ["draft"],
            "amounts": ["2.25"],
        },
        text,
    )
    back = Search.model_validate_json(text)
    check(
        "the JSON form reads back as the model it came from",
        back == original and type(back.types[0]) is Status,
        repr(back),
    )
    again = Search(**original.model_dump())
    check("model_dump reads back too", again == original, repr(again))
    schema = Search.model_json_schema()["properties"]
    check(
        "the schema states the members inside items",
        schema["types"]["items"].get("enum") == ["draft", "live"],
        repr(schema["types"]),
    )


# ── The ORM reads a stored container back through the same coercer ──────────


class Palette(TimestampMixin, Model):
    class Meta:
        table = "enum_containers_palette"

    id: int = OrmField(primary_key=True, auto=True)
    by_room: dict[str, Status] = OrmField(default_factory=dict)
    prices: dict[str, decimal.Decimal] = OrmField(default_factory=dict)


async def test_a_stored_container_hydrates_as_members(db: Database) -> None:
    print("\n── ORM hydration ──")
    await create_table_for_model(Palette, db=db, drop=True)
    row = Palette(by_room={"hall": "live"}, prices={"a": "1.10"})
    check(
        "construction reads the elements",
        row.by_room == {"hall": Status.LIVE}
        and row.prices == {"a": decimal.Decimal("1.10")},
        repr((row.by_room, row.prices)),
    )
    await row.save()
    loaded = await Palette.objects.get(id=row.id)
    check(
        "a JSONB dict of members hydrates as members",
        loaded.by_room == {"hall": Status.LIVE}
        and type(loaded.by_room["hall"]) is Status,
        repr(loaded.by_room),
    )
    check(
        "a JSONB dict of Decimals hydrates as Decimals",
        loaded.prices == {"a": decimal.Decimal("1.10")}
        and type(loaded.prices["a"]) is decimal.Decimal,
        repr(loaded.prices),
    )
    await db.execute("DROP TABLE IF EXISTS enum_containers_palette")


async def run_db_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await test_a_stored_container_hydrates_as_members(db)
    finally:
        await db.disconnect()


def main() -> bool:
    test_the_classes_stay_on_the_fast_path()
    test_every_engine_agrees()
    test_members_not_strings()
    test_round_trips()
    asyncio.run(run_db_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
