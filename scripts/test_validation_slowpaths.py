"""Model construction and string validation touch nothing every thread shares.

# hyper-test: unit

Run: uv run hyper-test validation_slowpaths

What was wrong
--------------
``User(...)`` read at 47-55 % of this machine's no-shared-state control across
twenty-four threads and ``model_validate_strings`` at 9-14 %. The scaling
ledger suspected TimestampMixin's datetime fields demoting every ORM model to
the hybrid init; they do not (every model in
``scripts/profile_construction_cprofile.py --eligibility-only`` is ultra-fast,
and the same columns without the mixin measured the same). A bisect with
``scripts/bench_validation_slowpaths_scaling.py`` found five shared objects,
each an ordinary object every constructing or validating thread took a
reference on:

* **the instance dictionary's shared keys.** The native ``init_model_full``
  (and ``json_loads_model``) asked the fresh instance for its ``__dict__``,
  which materialises one from the class's shared keys object and takes a
  reference on it: ``object.__new__(User).__dict__`` alone read 16 %, a built
  dict assigned 103 %. The native call now builds the dictionary and hands it
  over, as ``Model.from_record`` already did.
* **the compiled-specs capsule**, passed to the native call on every
  construction and never pinned (``pin_class`` pins tables, not a capsule).
  Native init with the capsule pinned: 23 % -> 81-140 %.
* **the specialised ``__init__``** every model without a post-init hook gets.
  It was a nested function, and a nested function gets no deferred reference
  counting — the type call took a reference on it per construction — and it
  read its two bound values from closure cells. Unpinned closure 29 %, pinned
  closure 30 %, a pinned top-level function 87 %; the whole shape 16-29 % ->
  105-114 %. It is now compiled at module level into a pinned per-class
  namespace.
* **``type``'s ``__instancecheck__`` descriptor and the model metaclass.**
  ``isinstance(x, Model)`` with a metaclass other than ``type`` looks the hook
  up on the metaclass and takes a reference on what it finds: 10 % -> 101 %.
* **``CONFIG_DEFAULTS``**, read by ``get_config_value`` for every class without
  its own config: 4 % -> 95 %; and ``parse_bool``'s truthy/falsy sets.

``model_validate_strings`` also unwrapped every field's annotation per call
through ``typing.get_origin`` (a tuple of typing's classes built per call);
the coercion loop alone read 4-7 % with ``contextlib.suppress`` OR with a
plain try/except, so the suppress the ledger named was not the cap. The
coercions are now a pinned per-class table decided at class creation, the
suppress a try/except, and the validate a module function rather than a
classmethod reached by name.

What this proves
----------------
The OBJECTS: capsule, fast ``__init__`` (top level, no closure, pinned) and
its namespace, the coercion table, the metaclass and ``type``'s check
descriptors, ``CONFIG_DEFAULTS`` and the boolean sets are immortal — for a
plain schema, an ORM model with TimestampMixin and ``User``, and after a
rebuild.

The ANSWERS the new shapes must not move: the native call gives the instance
a dictionary holding exactly the fields and the three bookkeeping keys, in
order, and nothing an earlier write left there (the constructor decides every
attribute, as pydantic's does); construction still refuses a positional
argument with ``TypeError`` and a bad value with ``ValidationErrors`` naming
the field; a subclass builds with its own fields; ``isinstance`` answers the
same; and string coercion converts int, float, bool and ``int | None``,
drops an empty numeric so the default applies, leaves an unparseable string
for validation to refuse by name, passes non-strings and unknown keys
through, never mutates the caller's mapping, and accepts any Mapping.

Measured peak RSS: the file finishes in well under a second, before the
runner's sampler takes a sample. One interpreter, no threads, a few classes.
"""

import inspect
import sys
from pathlib import Path
from types import MappingProxyType

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.conf import FALSY_STRINGS, TRUTHY_STRINGS  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.validation.core import BaseModel  # noqa: E402
from hyperdjango.validation.core.config import (  # noqa: E402
    CONFIG_DEFAULTS,
    ConfigDict,
)
from hyperdjango.validation.core.model import _ModelMeta  # noqa: E402
from hyperdjango.validation.core.validator import ValidationErrors  # noqa: E402

_BOOKKEEPING = ("__pydantic_fields_set__", "__pydantic_extra__", "__pydantic_private__")


class FormPayload(BaseModel):
    name: str
    age: int
    ratio: float
    active: bool
    limit: int | None = None
    tags: list[str] = []


class Point(BaseModel):
    x: int
    y: int = 0


class Point3(Point):
    z: int = 0


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")

    x: int


class StampedRow(TimestampMixin, Model):
    class Meta:
        table = "validation_slowpaths_rows"

    id: int = Field(primary_key=True)
    title: str = Field(default="", max_length=40)


def _field_errors(exc: ValidationErrors) -> set[str]:
    return {error.field for error in exc.errors}


def check_native_hands_over_a_fresh_dict() -> None:
    for label, run in (
        (
            "init_model_full",
            lambda inst: native.init_model_full(
                inst,
                {"x": 3},
                Point.__dhi_compiled_specs__,
                Point.__dhi_extra_mode_int__,
            ),
        ),
        (
            "json_loads_model",
            lambda inst: native.json_loads_model(
                '{"x": 3}',
                inst,
                Point.__dhi_compiled_specs__,
                Point.__dhi_extra_mode_int__,
            ),
        ),
    ):
        instance = object.__new__(Point)
        object.__setattr__(instance, "stray", "left by an earlier write")
        result = run(instance)
        check(
            f"{label}: validates",
            result is None or not isinstance(result, list),
            repr(result),
        )
        held = vars(instance)
        check(
            f"{label}: the instance holds exactly its fields and the bookkeeping, in order",
            list(held) == ["x", "y", *_BOOKKEEPING],
            repr(list(held)),
        )
        check(f"{label}: nothing an earlier write left survives", "stray" not in held)
        check(
            f"{label}: values and fields-set",
            held["x"] == 3
            and held["y"] == 0
            and held["__pydantic_fields_set__"] == {"x"},
            repr(held),
        )

    loose = Loose(x=1, extra_key="kept")
    check(
        "extra='allow' keeps its extras in the handed-over dict",
        loose.__pydantic_extra__ == {"extra_key": "kept"} and loose.x == 1,
        repr(vars(loose)),
    )


def check_capsules_pinned() -> None:
    for cls in (Point, Point3, FormPayload, StampedRow, User):
        check(
            f"{cls.__name__}: compiled specs capsule is immortal",
            is_immortal(cls.__dhi_compiled_specs__),
        )
    Point3.model_rebuild(force=True)
    check(
        "a rebuilt class's capsule is immortal",
        is_immortal(Point3.__dhi_compiled_specs__),
    )


def check_fast_init_shape() -> None:
    for cls in (Point, Point3, StampedRow):
        init = cls.__init__
        check(
            f"{cls.__name__}: has the specialised init",
            init.__dict__.get("_dhi_managed") is True,
        )
        check(f"{cls.__name__}: init reads no closure cell", init.__closure__ is None)
        check(
            f"{cls.__name__}: init is a top-level function (deferred reference counting)",
            not init.__code__.co_flags & inspect.CO_NESTED,
        )
        check(f"{cls.__name__}: init is immortal", is_immortal(init))
        check(
            f"{cls.__name__}: init's namespace is immortal",
            is_immortal(init.__globals__),
        )
    check("each class binds its own specs", Point.__init__ is not Point3.__init__)

    p3 = Point3(x=1, z=5)
    check(
        "subclass builds with its own fields",
        (p3.x, p3.y, p3.z) == (1, 0, 5),
        repr(vars(p3)),
    )
    row = StampedRow(id=7, title="t")
    check("timestamped model builds", (row.id, row.title) == (7, "t"), repr(vars(row)))

    try:
        Point(1)
    except TypeError:
        refused_positional = True
    else:
        refused_positional = False
    check("a positional argument is still a TypeError", refused_positional)

    try:
        Point(x="not a number")
    except ValidationErrors as exc:
        fields = _field_errors(exc)
    else:
        fields = set()
    check("a bad value is refused naming its field", fields == {"x"}, repr(fields))


def check_isinstance_path_pinned() -> None:
    check("the model metaclass is immortal", is_immortal(_ModelMeta))
    check("its MRO is immortal", is_immortal(_ModelMeta.__mro__))
    check(
        "type.__instancecheck__ is immortal",
        is_immortal(type.__dict__["__instancecheck__"]),
    )
    check(
        "type.__subclasscheck__ is immortal",
        is_immortal(type.__dict__["__subclasscheck__"]),
    )
    check("isinstance answers True for an instance", isinstance(Point3(x=1), Point))
    check("isinstance answers False for a dict", not isinstance({"x": 1}, Point))
    check(
        "issubclass answers",
        issubclass(Point3, Point) and not issubclass(Point, Point3),
    )


def check_tables_pinned() -> None:
    check("CONFIG_DEFAULTS is immortal", is_immortal(CONFIG_DEFAULTS))
    check("TRUTHY_STRINGS is immortal", is_immortal(TRUTHY_STRINGS))
    check("FALSY_STRINGS is immortal", is_immortal(FALSY_STRINGS))
    table = FormPayload.__dhi_string_coercions__
    check(
        "the coercion table names int, float, bool and int | None fields only",
        table == {"age": int, "ratio": float, "active": bool, "limit": int},
        repr(table),
    )
    check("the coercion table is immortal", is_immortal(table))
    Point3.model_rebuild(force=True)
    check(
        "a rebuilt class's coercion table is immortal",
        is_immortal(Point3.__dhi_string_coercions__),
    )


def check_string_coercion_answers() -> None:
    validate = FormPayload.model_validate_strings
    given = {
        "name": "alice",
        "age": "37",
        "ratio": "0.75",
        "active": "Yes",
        "limit": "5",
    }
    before = dict(given)
    model = validate(given)
    check(
        "int, float, bool and int | None are coerced",
        (model.name, model.age, model.ratio, model.active, model.limit)
        == ("alice", 37, 0.75, True, 5),
        repr(vars(model)),
    )
    check("the caller's mapping is not mutated", given == before)

    for text, expected in (
        ("on", True),
        ("TRUE", True),
        ("0", False),
        ("off", False),
        ("", False),
    ):
        got = validate({"name": "a", "age": "1", "ratio": "1", "active": text}).active
        check(f"bool {text!r} -> {expected}", got is expected, repr(got))

    model = validate(
        {"name": "a", "age": "1", "ratio": "1", "active": "no", "limit": ""}
    )
    check("an empty int | None is dropped so the default applies", model.limit is None)

    try:
        validate({"name": "a", "age": "", "ratio": "1", "active": "no"})
    except ValidationErrors as exc:
        fields = _field_errors(exc)
    else:
        fields = set()
    check(
        "an empty required int is dropped and refused as missing",
        fields == {"age"},
        repr(fields),
    )

    try:
        validate({"name": "a", "age": "thirty", "ratio": "1", "active": "no"})
    except ValidationErrors as exc:
        fields = _field_errors(exc)
    else:
        fields = set()
    check("an unparseable int is refused by name", fields == {"age"}, repr(fields))

    try:
        validate({"name": "a", "age": "1", "ratio": "much", "active": "no"})
    except ValidationErrors as exc:
        fields = _field_errors(exc)
    else:
        fields = set()
    check("an unparseable float is refused by name", fields == {"ratio"}, repr(fields))

    model = validate(
        {"name": "a", "age": 4, "ratio": 2.5, "active": True, "tags": ["x"]}
    )
    check(
        "non-string values pass through untouched",
        (model.age, model.ratio, model.active, model.tags) == (4, 2.5, True, ["x"]),
        repr(vars(model)),
    )

    model = validate(
        MappingProxyType(
            {"name": "a", "age": "2", "ratio": "3", "active": "1", "unknown": "z"}
        )
    )
    check(
        "any Mapping is accepted and unknown keys are ignored",
        (model.age, model.ratio, model.active) == (2, 3.0, True),
        repr(vars(model)),
    )

    plain = {"name": "a", "age": 9, "ratio": 1.5, "active": False}
    strict_model = validate(plain, strict=True)
    direct = FormPayload.model_validate(plain)
    check(
        "strict skips coercion and validates as model_validate does",
        vars(strict_model) == vars(direct),
        repr((vars(strict_model), vars(direct))),
    )


def main() -> bool:
    check_native_hands_over_a_fresh_dict()
    check_capsules_pinned()
    check_fast_init_shape()
    check_isinstance_path_pinned()
    check_tables_pinned()
    check_string_coercion_answers()
    return finish()


if __name__ == "__main__":
    run_main(main)
