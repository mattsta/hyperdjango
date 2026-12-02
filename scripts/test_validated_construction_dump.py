"""A validated model is built into its own dictionary and dumped without a class lookup.

# hyper-test: unit

Run: uv run hyper-test validated_construction_dump

What was wrong
--------------
Three shared objects held a model with a custom validator — built by the
Python standard ``__init__`` path — far below the machine's no-shared-state
control across twenty-four threads, measured piece by piece with
``scripts/bench_validated_dump_scaling.py``:

* **the class's shared keys, at dump time.** The standard path stored each
  field onto the bare instance with ``object.__setattr__``, into its inline
  value slots; the first read of ``__dict__`` afterwards — which every native
  dump makes — materialised a dictionary from the CLASS's shared keys and took
  a reference on them, the cost the native init stopped paying at
  construction, moved to the dump. The path (and ``model_construct``) now build
  the dictionary and hand it over, as the native init and ``from_record`` do.
* **the class attribute lookup by a fresh name.** ``dump_model_compiled`` was
  handed its class's compiled specs and ignored them: it looked
  ``__dhi_compiled_specs__`` up again with ``PyObject_GetAttrString``, which
  builds a new, never-interned name per call. The type attribute cache is keyed
  on interned names, so every call missed it and walked the MRO the slow way:
  a class attribute read by a fresh name ran at 9 % of control, by an interned
  one at 103 %; the dump at 12 % against 111 % for ``dump_model_to_json``, the
  same walk reading its capsule. The dump now reads the capsule it is given; a
  nested model's specs, the nested ``__dhi_native_dump_ok__`` read (both
  dumps), the ``model_dump`` fallback and the ``strip``/``lower``/``upper``
  field transforms use names interned and pinned at module exec.
* **the bound validators.** ``__dhi_field_validator_funcs__`` and the model
  validator lists held methods bound to the class — ordinary objects every
  constructing thread took a reference on per call (one called alone: 3 %).
  They are now pinned tuples.

Measured at 24 threads, percent of control (loaded host, read the direction):
validated construct 48 % -> 82 %, validated construct + dump 6 % -> 83 %,
ultra-fast construct + dump 13 % -> 86-239 %, native dump alone 12 % -> 91 %.

What this proves
----------------
The MECHANISMS: a standard-path instance (and a ``model_construct`` one) holds
a real dictionary from construction — the garbage collector sees one dict, not
the inline values — whose keys are the fields in declaration order followed by
the three bookkeeping keys, exactly as the native init lays them out;
``dump_model_compiled`` walks the specs it is handed, not the instance's class's;
the validator tables are immortal tuples of immortal callables.

The ANSWERS the new shapes must not move: field and model validators run and
see the validated values, extras are kept (allow) or refused by name (forbid),
a missing required field and a validator failure are refused by name, an
attribute written onto the bare instance before ``__init__`` is not carried
(the constructor decides every attribute, as the native one does), a frozen
model still refuses assignment, the native and Python dumps agree for flat,
nested and optional-nested models (python and JSON mode), a nested model whose
own dump is not its specs (a computed field) is dumped by its own
``model_dump``, and the native ``strip``/``to_lower``/``to_upper`` transforms
still apply.

Measured peak RSS: the file finishes in well under a second, before the
runner's sampler takes a sample. One interpreter, no threads, a few classes.
"""

import gc
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import _hyperdjango_native as native  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.validation.core import (  # noqa: E402
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)
from hyperdjango.validation.core.functional_validators import (  # noqa: E402
    computed_field,
)
from hyperdjango.validation.core.validator import ValidationErrors  # noqa: E402

_BOOKKEEPING = ("__pydantic_fields_set__", "__pydantic_extra__", "__pydantic_private__")


class Checked(BaseModel):
    name: str
    count: int = 0
    tag: str = "t"

    @field_validator("name")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def _after(self):
        if self.count < 0:
            raise ValueError("count must not be negative")
        return self


class CheckedAllow(Checked):
    model_config = ConfigDict(extra="allow")


class CheckedForbid(Checked):
    model_config = ConfigDict(extra="forbid")


class CheckedFrozen(Checked):
    model_config = ConfigDict(frozen=True)


class Inner(BaseModel):
    x: int = 1


class InnerComputed(BaseModel):
    x: int = 1

    @computed_field
    @property
    def doubled(self) -> int:
        return self.x * 2


class Outer(BaseModel):
    label: str = "o"
    inner: Inner = Inner()
    maybe: Inner | None = None


class OuterComputed(BaseModel):
    inner: InnerComputed = InnerComputed()


class Narrow(BaseModel):
    name: str = ""


class Transforms(BaseModel):
    stripped: str = Field(default="", strip_whitespace=True)
    lowered: str = Field(default="", to_lower=True)
    raised: str = Field(default="", to_upper=True)


def _holds_a_dict(instance: object) -> bool:
    """Whether the collector sees ONE dict for the instance's attributes.

    An instance whose values sit in their inline slots is traversed value by
    value; one that holds a dictionary is traversed as that dictionary. Read
    without touching ``__dict__``, which would materialise one.
    """
    return any(
        type(r) is dict and "__pydantic_fields_set__" in r
        for r in gc.get_referents(instance)
    )


def check_standard_path_hands_over_a_dict() -> None:
    check("Checked takes the standard path", not Checked.__dhi_use_ultra_fast__)
    built = Checked(name="  ann ", count=2)
    check("the standard path's instance holds a real dict", _holds_a_dict(built))
    check(
        "its keys are the fields in order, then the bookkeeping keys",
        list(vars(built)) == ["name", "count", "tag", *_BOOKKEEPING],
        f"keys={list(vars(built))}",
    )
    check(
        "validators ran and fields_set names what was given",
        built.name == "ann"
        and built.count == 2
        and built.tag == "t"
        and built.__pydantic_fields_set__ == {"name", "count"}
        and built.__pydantic_extra__ is None,
    )
    constructed = Checked.model_construct(name="raw")
    check("model_construct's instance holds a real dict", _holds_a_dict(constructed))
    check(
        "model_construct keeps values unvalidated and fills defaults",
        list(vars(constructed)) == ["name", "count", "tag", *_BOOKKEEPING]
        and constructed.name == "raw"
        and constructed.count == 0
        and constructed.__pydantic_fields_set__ == {"name"},
    )


def check_standard_path_answers() -> None:
    allowed = CheckedAllow(name="a", extra_key=5)
    check(
        "extra='allow' keeps the extras",
        allowed.__pydantic_extra__ == {"extra_key": 5}
        and allowed.model_extra == {"extra_key": 5},
    )
    refused: set[str] = set()
    try:
        CheckedForbid(name="a", extra_key=5)
    except ValidationErrors as exc:
        refused = {e.field for e in exc.errors}
    check(
        "extra='forbid' refuses the extra by name",
        refused == {"extra_key"},
        f"{refused}",
    )
    missing: set[str] = set()
    try:
        Checked(count=1)
    except ValidationErrors as exc:
        missing = {e.field for e in exc.errors}
    check(
        "a missing required field is refused by name", missing == {"name"}, f"{missing}"
    )
    after_refused = False
    try:
        Checked(name="a", count=-1)
    except ValueError, ValidationErrors:
        after_refused = True
    check("the after model validator sees the validated values", after_refused)

    bare = object.__new__(Checked)
    # dynamic-attr: the subject is a write onto a bare instance before __init__
    object.__setattr__(bare, "stray", 1)
    Checked.__init__(bare, name="b")
    check(
        "an attribute written before __init__ is not carried",
        "stray" not in vars(bare) and bare.name == "b",
    )
    frozen = CheckedFrozen(name="f")
    frozen_refused = False
    try:
        frozen.name = "g"
    except TypeError, ValueError, ValidationErrors, AttributeError:
        frozen_refused = True
    check(
        "a frozen standard-path model still refuses assignment",
        frozen_refused and frozen.name == "f",
    )


def check_dump_reads_the_capsule_given() -> None:
    built = Checked(name="n", count=3)
    python_dump = built.model_dump(
        exclude_none=False, by_alias=False, mode="python", round_trip=True
    )
    native_dump = native.dump_model_compiled(built, Checked.__dhi_compiled_specs__)
    check(
        "the native dump of a standard-path instance matches the Python one",
        native_dump == {"name": "n", "count": 3, "tag": "t"}
        and native_dump == built.model_dump(),
        f"native={native_dump!r} python={python_dump!r}",
    )
    narrow = native.dump_model_compiled(built, Narrow.__dhi_compiled_specs__)
    check(
        "the dump walks the specs it is handed, not the instance's class's",
        narrow == {"name": "n"},
        f"narrow={narrow!r}",
    )


def check_nested_dumps() -> None:
    outer = Outer(inner=Inner(x=4))
    check(
        "a nested model dumps through its own class's specs",
        outer.model_dump() == {"label": "o", "inner": {"x": 4}, "maybe": None},
        f"{outer.model_dump()!r}",
    )
    with_maybe = Outer(maybe=Inner(x=9))
    check(
        "an optional nested model dumps when present",
        with_maybe.model_dump()["maybe"] == {"x": 9},
    )
    check(
        "the JSON dump of nested and optional-nested models",
        json.loads(outer.model_dump_json())
        == {"label": "o", "inner": {"x": 4}, "maybe": None}
        and json.loads(with_maybe.model_dump_json())["maybe"] == {"x": 9},
        f"{outer.model_dump_json()!r}",
    )
    computed = OuterComputed(inner=InnerComputed(x=5))
    check(
        "a nested model whose specs are not its dump answers with its own model_dump",
        computed.model_dump() == {"inner": {"x": 5, "doubled": 10}},
        f"{computed.model_dump()!r}",
    )


def check_transforms_apply() -> None:
    t = Transforms(stripped="  s  ", lowered="LoW", raised="up")
    check(
        "strip / to_lower / to_upper still apply on the native init",
        (t.stripped, t.lowered, t.raised) == ("s", "low", "UP"),
        f"{(t.stripped, t.lowered, t.raised)!r}",
    )


def check_validator_tables_pinned() -> None:
    funcs = Checked.__dhi_field_validator_funcs__
    after = Checked.__dhi_model_validators_after__
    check(
        "the field validator table is an immortal dict of immortal tuples of immortal callables",
        is_immortal(funcs)
        and all(type(v) is tuple and is_immortal(v) for v in funcs.values())
        and all(is_immortal(fn) for v in funcs.values() for fn in v),
    )
    check(
        "the model validator tables are immortal tuples of immortal callables",
        type(after) is tuple
        and is_immortal(after)
        and len(after) == 1
        and all(is_immortal(fn) for fn in after)
        and is_immortal(Checked.__dhi_model_validators_before__),
    )


def main() -> bool:
    check_standard_path_hands_over_a_dict()
    check_standard_path_answers()
    check_dump_reads_the_capsule_given()
    check_nested_dumps()
    check_transforms_apply()
    check_validator_tables_pinned()
    return finish()


if __name__ == "__main__":
    run_main(main)
