"""A frozendict (PEP 814) is a mapping wherever the platform READS one, and is refused by name wherever it would be WRITTEN into.

# hyper-test: unit

Run: uv run hyper-test frozendict_codecs

What was wrong
--------------
CPython 3.15's builtin ``frozendict`` is not a dict subclass: ``isinstance(fd,
dict)`` is False and the C check ``PyDict_Check`` is false for one. Every
native and Python site that asked "is this a dict?" therefore treated a
frozendict as an unknown object. The JSON writers refused it as a type with no
JSON form; the template engine looked its keys up as ATTRIBUTES, so
``{{ d.k }}`` and ``{{ d['k'] }}`` rendered nothing; a model field annotated
``dict`` refused one; the Python JSON form (``serialize_for_json``) wrote its
``str()`` — ``"frozendict({'a': 1})"`` — into the document; a serializer read
every field of a frozendict row as missing; and a bind parameter reached the
``str()`` fallback and was sent as its repr.

What this proves
----------------
* JSON (response, ``fast_json_dumps``, template ``tojson``, a model's JSON
  form): a frozendict is a JSON object, top level and nested, with the
  non-str-key refusal intact. A bind parameter refuses it by name — a stored
  document reads back as a dict — with its place in the document.
* Templates: attribute and subscript access, ``.items()``, ``.get()``, ``in``,
  ``is mapping``, ``|items``, ``|dictsort``, ``|tojson``, ``|xmlattr``,
  ``|selectattr``/``|map``/``|sort``/``|groupby`` by attribute over a list of
  frozendicts — on a frozendict context value AND with a frozendict as the
  whole context. A top-level ``{% set %}`` over a frozendict context renders
  into a scope of its own (as over a dict) and leaves the context untouched;
  ``{% set ns.x = ... %}`` where ``ns`` is a frozendict raises TypeError
  naming the frozendict.
* Models: a lax ``dict[str, int]`` / ``dict`` field given a frozendict holds a
  dict of its items (native init and the Python validator alike); a strict
  one refuses it by name. A ``frozendict[K, V]`` field is the typed reader: it
  restores a frozendict from a dict, from a frozendict and from its JSON text,
  reading keys and values by K and V. A nested model, a list of models and
  ``model_validate`` read a frozendict mapping. ``model_dump`` gives a
  frozendict back as a frozendict (native and Python dumps).
* Batch validation and serializers read a frozendict row like a dict.

Peak RSS: under 100 MB — every value is a handful of items.
"""

from __future__ import annotations

from hyperdjango.native import fast_json_dumps, fast_json_loads, json_dumps_bind
from hyperdjango.response import Response
from hyperdjango.serializers import Serializer, SerializerField
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import (
    BaseModel,
    Field,
    ValidationErrors,
    field_validator,
)
from hyperdjango.validation.core.batch import (
    validate_model_batch,
    validate_users_batch,
)
from hyperdjango.validation.core.model import serialize_for_json

FD = frozendict({"a": 1, "b": "x"})
ENGINE = TemplateEngine()


def _raises(fn: object, exc_type: type[BaseException], *needles: str) -> str:
    """'' when ``fn()`` raised ``exc_type`` whose text holds every needle, else
    what happened instead."""
    assert callable(fn)
    try:
        got = fn()
    except exc_type as exc:
        text = str(exc)
        missing = [n for n in needles if n not in text]
        return f"message {text!r} lacks {missing!r}" if missing else ""
    # blind-except: any other exception is the finding, reported by type and text
    except Exception as exc:  # noqa: BLE001
        return f"raised {type(exc).__name__}: {exc}"
    return f"returned {got!r}"


# ── JSON ────────────────────────────────────────────────────────────────────


def json_writers() -> None:
    check(
        "fast_json_dumps writes a frozendict as an object",
        fast_json_dumps(FD) == b'{"a":1,"b":"x"}',
        repr(fast_json_dumps(FD)),
    )
    nested = [FD, {"k": frozendict({"z": [1, frozendict({"n": None})]})}]
    body = fast_json_dumps(nested)
    check(
        "a frozendict nested in a list and a dict is an object",
        body == b'[{"a":1,"b":"x"},{"k":{"z":[1,{"n":null}]}}]',
        repr(body),
    )
    check(
        "the object reads back as the dict of the frozendict's items",
        fast_json_loads(body) == [dict(FD), {"k": {"z": [1, {"n": None}]}}],
    )
    check(
        "Response.json writes a frozendict body",
        Response.json(FD).body == b'{"a":1,"b":"x"}',
        repr(Response.json(FD).body),
    )
    check(
        "an empty frozendict is {}",
        fast_json_dumps(frozendict()) == b"{}",
    )
    detail = _raises(
        lambda: fast_json_dumps(frozendict({1: "a"})), TypeError, "must be str", "int"
    )
    check("a non-str key in a frozendict is refused by name", detail == "", detail)
    detail = _raises(
        lambda: json_dumps_bind(FD), ValueError, "frozendict", "not a JSON value"
    )
    check("a bind parameter refuses a frozendict by name", detail == "", detail)
    detail = _raises(
        lambda: json_dumps_bind({"a": [frozendict({"b": 1})]}),
        ValueError,
        "at ['a'][0]",
        "frozendict",
    )
    check(
        "a frozendict inside a bind parameter is refused at its place",
        detail == "",
        detail,
    )
    check(
        "serialize_for_json gives a frozendict's JSON form as an object",
        serialize_for_json(frozendict({"a": frozendict({"b": 2})})) == {"a": {"b": 2}},
        repr(serialize_for_json(frozendict({"a": frozendict({"b": 2})}))),
    )


# ── Templates ───────────────────────────────────────────────────────────────


def _render(source: str, context: dict | frozendict) -> str:
    return ENGINE.render_string(source, context)


_READS: tuple[tuple[str, str, str], ...] = (
    ("attribute", "{{ d.a }}|{{ d.b }}", "1|x"),
    ("subscript", "{{ d['a'] }}|{{ d['b'] }}", "1|x"),
    ("items()", "{% for k, v in d.items() %}{{ k }}={{ v }};{% endfor %}", "a=1;b=x;"),
    ("get()", "{{ d.get('a') }}|{{ d.get('zz', 'none') }}", "1|none"),
    ("in", "{% if 'a' in d %}yes{% endif %}{% if 'zz' in d %}no{% endif %}", "yes"),
    ("is mapping", "{% if d is mapping %}map{% endif %}", "map"),
    ("|items", "{% for k, v in d|items %}{{ k }}{{ v }}{% endfor %}", "a1bx"),
    ("|dictsort", "{% for k, v in d|dictsort %}{{ k }}{{ v }}{% endfor %}", "a1bx"),
    ("|tojson", "{{ d|tojson }}", '{"a": 1, "b": "x"}'),
    ("|length", "{{ d|length }}", "2"),
    ("iteration", "{% for k in d %}{{ k }}{% endfor %}", "ab"),
    ("missing key", "[{{ d.zz }}]", "[]"),
)


def templates_read_a_frozendict() -> None:
    for label, source, want in _READS:
        try:
            got = _render(source, {"d": FD})
        # blind-except: a render failure is the finding, reported by its text
        except Exception as exc:  # noqa: BLE001
            got = f"raised {type(exc).__name__}: {exc}"
        check(f"template {label} on a frozendict value", got == want, repr(got))
    rows = [frozendict({"a": "2", "g": "y"}), frozendict({"a": "1", "g": "y"})]
    cases = (
        ("selectattr", "{{ rows|selectattr('a', 'equalto', '1')|list|length }}", "1"),
        ("map(attribute)", "{{ rows|map(attribute='a')|join(',') }}", "2,1"),
        (
            "sort(attribute)",
            "{{ rows|sort(attribute='a')|map(attribute='a')|join(',') }}",
            "1,2",
        ),
        (
            "groupby",
            "{% for g in rows|groupby('g') %}{{ g.grouper }}:{{ g.list|length }}{% endfor %}",
            "y:2",
        ),
    )
    dict_rows = [dict(row) for row in rows]
    for label, source, want in cases:
        got = _render(source, {"rows": rows})
        as_dicts = _render(source, {"rows": dict_rows})
        check(
            f"template {label} over frozendict rows",
            got == want,
            f"{got!r}; over dict rows the same template renders {as_dicts!r}",
        )
    got = _render("<p{{ d|xmlattr }}>", {"d": frozendict({"id": "n", "class": "c"})})
    check("template |xmlattr on a frozendict", got == '<p id="n" class="c">', repr(got))


def templates_frozendict_context() -> None:
    ctx = frozendict({"name": "ada", "n": 3, "d": FD})
    got = _render("{{ name }}/{{ n }}/{{ d.a }}", ctx)
    check("a frozendict as the whole context is read", got == "ada/3/1", repr(got))
    got = _render("{% if n > 2 %}big{% endif %}{% if name %}!{% endif %}", ctx)
    check("quick branch tests read a frozendict context", got == "big!", repr(got))
    got = _render(
        "{% set name = 'bob' %}{% set extra = n + 1 %}{{ name }}/{{ extra }}", ctx
    )
    check(
        "a top-level {% set %} over a frozendict context renders into its own scope",
        got == "bob/4",
        repr(got),
    )
    check(
        "the frozendict context is left as it was",
        ctx == frozendict({"name": "ada", "n": 3, "d": FD}),
        repr(ctx),
    )
    got = _render("{% set x %}cap{% endset %}{{ x }}{{ name }}", ctx)
    check("a {% set %} block over a frozendict context", got == "capada", repr(got))
    got = _render(
        "{% for i in [1, 2] %}{% set y = i %}{{ y }}{{ name }}{% endfor %}", ctx
    )
    check("a loop scope over a frozendict context", got == "1ada2ada", repr(got))
    detail = _raises(
        lambda: _render("{% set d.a = 5 %}{{ d.a }}", {"d": FD}),
        TypeError,
        "frozendict",
        "'a'",
    )
    check(
        "{% set ns.x %} on a frozendict raises TypeError naming it",
        detail == "",
        detail,
    )
    check("the frozendict value was not written", frozendict({"a": 1, "b": "x"}) == FD)


# ── Models ──────────────────────────────────────────────────────────────────


class LaxDictBox(BaseModel):
    value: dict[str, int]


class BareDictBox(BaseModel):
    value: dict


class StrictDictBox(BaseModel):
    value: dict[str, int] = Field(strict=True)


class PythonPathDictBox(BaseModel):
    """A field validator on another field keeps this class off the ultra-fast
    native init, so ``value`` is checked by the Python validator."""

    value: dict[str, int]
    tag: str = "t"

    @field_validator("tag")
    @classmethod
    def _tag(cls, tag: str) -> str:
        return tag


class FrozenBox(BaseModel):
    value: frozendict[str, int]


class FrozenIntKeyBox(BaseModel):
    value: frozendict[int, str]


class BareFrozenBox(BaseModel):
    value: frozendict


class StrictFrozenBox(BaseModel):
    value: frozendict[str, int] = Field(strict=True)


class Inner(BaseModel):
    x: int


class Outer(BaseModel):
    inner: Inner
    items: list[Inner] = Field(default_factory=list)


def models_read_a_frozendict_as_a_dict() -> None:
    for box in (LaxDictBox, BareDictBox, PythonPathDictBox):
        got = box(value=frozendict({"a": 1, "b": 2})).value
        check(
            f"{box.__name__}: a lax dict field holds a dict of a frozendict's items",
            type(got) is dict and got == {"a": 1, "b": 2},
            repr(got),
        )
        got = box.model_validate({"value": frozendict({"a": 1})}).value
        check(
            f"{box.__name__}: model_validate reads it the same way",
            type(got) is dict and got == {"a": 1},
            repr(got),
        )
    check(
        "the lax native class is on the ultra-fast path (the native check ran)",
        LaxDictBox.__dhi_use_ultra_fast__ is True,
    )
    check(
        "the Python-path class is not (the Python validator ran)",
        PythonPathDictBox.__dhi_use_ultra_fast__ is False,
    )
    detail = _raises(
        lambda: StrictDictBox(value=frozendict({"a": 1})),
        ValidationErrors,
        "Expected exactly dict, got frozendict",
    )
    check("a strict dict field refuses a frozendict by name", detail == "", detail)
    detail = _raises(
        lambda: LaxDictBox(value=frozendict({"a": "x"})), ValidationErrors, "'a'"
    )
    check("a frozendict's values are still checked by V", detail == "", detail)


def frozendict_fields_are_the_typed_reader() -> None:
    for label, raw in (("a dict", {"a": 1}), ("a frozendict", frozendict({"a": 1}))):
        got = FrozenBox(value=raw).value
        check(
            f"frozendict[str, int] from {label}",
            type(got) is frozendict and got == frozendict({"a": 1}),
            repr(got),
        )
    box = FrozenBox(value={"a": 1, "b": 2})
    text = box.model_dump_json()
    check(
        "frozendict[str, int] dumps to a JSON object",
        text == '{"value":{"a":1,"b":2}}',
        text,
    )
    back = FrozenBox.model_validate_json(text).value
    check(
        "and reads its JSON text back as the frozendict",
        type(back) is frozendict and back == box.value,
        repr(back),
    )
    dumped = box.model_dump()["value"]
    check(
        "model_dump gives a frozendict back as a frozendict",
        type(dumped) is frozendict and dumped == box.value,
        repr(dumped),
    )
    json_form = box.model_dump(mode="json")["value"]
    check(
        "model_dump(mode='json') gives its object",
        type(json_form) is dict and json_form == {"a": 1, "b": 2},
        repr(json_form),
    )
    int_keys = FrozenIntKeyBox.model_validate_json('{"value":{"1":"a","2":"b"}}').value
    check(
        "frozendict[int, str] reads its keys' text back as ints",
        type(int_keys) is frozendict and int_keys == frozendict({1: "a", 2: "b"}),
        repr(int_keys),
    )
    text = FrozenIntKeyBox(value=int_keys).model_dump_json()
    check(
        "and spells them as their text in its JSON form",
        text == '{"value":{"1":"a","2":"b"}}',
        text,
    )
    detail = _raises(
        lambda: FrozenBox(value={"a": "not an int"}), ValidationErrors, "'a'"
    )
    check("frozendict[str, int] refuses a value V refuses", detail == "", detail)
    detail = _raises(lambda: FrozenBox(value=[1]), ValidationErrors, "frozendict")
    check("frozendict[str, int] refuses a non-mapping by name", detail == "", detail)
    bare = BareFrozenBox(value={"k": [1, 2]}).value
    check(
        "a bare frozendict field reads a dict as a frozendict",
        type(bare) is frozendict and bare == frozendict({"k": [1, 2]}),
        repr(bare),
    )
    detail = _raises(
        lambda: StrictFrozenBox(value={"a": 1}),
        ValidationErrors,
        "Expected exactly frozendict, got dict",
    )
    check("a strict frozendict field refuses a dict by name", detail == "", detail)
    schema = FrozenBox.model_json_schema()["properties"]["value"]
    check(
        "a frozendict[str, int] field's JSON Schema is an object of integers",
        schema.get("type") == "object"
        and schema.get("additionalProperties") == {"type": "integer"},
        repr(schema),
    )
    detail = _raises(
        lambda: BareFrozenBox(value=frozendict({1: "a"})).model_dump_json(),
        TypeError,
        "must be str",
    )
    check(
        "a non-str key under a bare frozendict field is refused by name",
        detail == "",
        detail,
    )


def nested_models_read_a_frozendict() -> None:
    outer = Outer(
        inner=frozendict({"x": 1}),
        items=[frozendict({"x": 2}), {"x": 3}],
    )
    check(
        "a nested model is built from a frozendict mapping",
        isinstance(outer.inner, Inner) and outer.inner.x == 1,
        repr(outer.inner),
    )
    check(
        "a list of models takes frozendict elements",
        [i.x for i in outer.items] == [2, 3],
        repr(outer.items),
    )
    got = Outer.model_validate(frozendict({"inner": {"x": 4}}))
    check("model_validate reads a frozendict", got.inner.x == 4, repr(got))


# ── Batch validation and serializers ───────────────────────────────────────


def batch_and_serializers_read_a_frozendict() -> None:
    users = [
        frozendict({"name": "ada", "email": "ada@example.com", "age": 30}),
        {"name": "bob", "email": "bob@example.com", "age": 40},
    ]
    result = validate_users_batch(users)
    check(
        "batch user validation reads a frozendict row",
        result.valid_count == 2,
        repr(result),
    )
    check(
        "the ultra-fast model batch path is taken",
        Inner.__dhi_use_ultra_fast__ is True,
    )
    got = validate_model_batch([frozendict({"x": 1}), frozendict({"x": "no"})], Inner)
    check(
        "batch model validation reads frozendict rows",
        got[0] is None and got[1] is not None,
        repr(got),
    )

    class RowSerializer(Serializer):
        a: int = SerializerField()
        b: str = SerializerField()

    data = RowSerializer(obj=FD).data
    check(
        "a serializer reads a frozendict row by key",
        data == {"a": 1, "b": "x"},
        repr(data),
    )

    class DottedSerializer(Serializer):
        a: int = SerializerField(source="inner.a")

    data = DottedSerializer(obj={"inner": FD}).data
    check("a dotted source walks through a frozendict", data == {"a": 1}, repr(data))


def main() -> bool:
    json_writers()
    templates_read_a_frozendict()
    templates_frozendict_context()
    models_read_a_frozendict_as_a_dict()
    frozendict_fields_are_the_typed_reader()
    nested_models_read_a_frozendict()
    batch_and_serializers_read_a_frozendict()
    return finish()


if __name__ == "__main__":
    run_main(main)
