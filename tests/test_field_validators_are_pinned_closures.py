"""Validation gate: a field's validator is a closure pinned with its cells.

A model built through the standard ``__init__`` (any model with a custom
validator) calls one validator per field per construction, from every thread,
and the native init calls a container field's element coercer per element.
Two shapes were measured for that bound call:

* a closure over the field name and its constraint row with ORDINARY cells:
  every call takes a reference on each cell, one object all threads share —
  the field validator read 8 % of the machine's control at 24 threads (rule 4);
* a closure whose cells are pinned with it (``immortal.bind`` /
  ``immortal.pin_closure``): 6.63x on 3.15.

This holds the second shape for every validator built that way — a natively
checked field, the same with custom validators, the ``Optional`` wrapper, the
general check for what the native plan cannot express (which reads a pinned
frozen spec), the container element coercers, and the mutable-default copies:
``copy.deepcopy`` of an empty list read 22 %, so an empty ``list``/``dict``/
``set`` default is built by its own type, and a construction with one went
from 67 % to 94 %.
"""

import types

from hyperdjango.enums import StrEnum
from hyperdjango.immortal import is_immortal
from hyperdjango.validation.core import BaseModel, Field, field_validator
from hyperdjango.validation.core.model import _copied_default_factory, fresh_default


def _cells(fn: types.FunctionType) -> dict[str, object]:
    """What a closure reads through its cells, by variable name."""
    return {
        name: cell.cell_contents
        for name, cell in zip(
            fn.__code__.co_freevars, fn.__closure__ or (), strict=True
        )
    }


def _assert_pinned_closure(fn: object, label: str) -> dict[str, object]:
    assert isinstance(fn, types.FunctionType), (
        f"{label}: {type(fn).__name__} — build it with immortal.bind or pin_closure; "
        f"functools.partial is forbidden (docs/performance-ramp.md rule 18)"
    )
    assert is_immortal(fn), f"{label}: the closure is not pinned"
    for cell in fn.__closure__ or ():
        assert is_immortal(cell), f"{label}: a cell is not pinned"
        assert is_immortal(cell.cell_contents), (
            f"{label}: {cell.cell_contents!r} is held unpinned"
        )
    return _cells(fn)


class _Shapes(BaseModel):
    count: int = Field(ge=0)
    title: str = Field(max_length=40)
    note: str | None = None
    label: str = ""

    @field_validator("label")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


def test_native_field_validators_are_pinned_closures() -> None:
    validators = {spec[0]: spec[5] for spec in _Shapes.__dhi_fast_fields__}
    for name in ("count", "title", "note", "label"):
        _assert_pinned_closure(validators[name], name)


def test_the_closures_validate_as_before() -> None:
    row = _Shapes(count=3, title="t", note=None, label="  x  ")
    assert (row.count, row.title, row.note, row.label) == (3, "t", None, "x")
    for bad in ({"count": -1, "title": "t"}, {"count": 1, "title": "t" * 41}):
        try:
            _Shapes(**bad)
        except Exception as exc:  # the engine's ValidationErrors
            assert type(exc).__name__ == "ValidationErrors", type(exc)
        else:
            raise AssertionError(f"{bad} was accepted")


class _Tone(StrEnum):
    WARM = "warm"
    COOL = "cool"


class _General(BaseModel):
    tone: _Tone
    tags: list[str] = []
    meta: dict[str, int] = {}
    label: str = ""

    @field_validator("label")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()


def test_the_general_validator_is_a_pinned_closure_over_a_pinned_spec() -> None:
    validator = {spec[0]: spec[5] for spec in _General.__dhi_fast_fields__}["tone"]
    spec = _assert_pinned_closure(validator, "tone")["first"]
    assert spec.enum_members is _Tone._value2member_map_


def test_the_enum_fast_path_coerces_as_the_class_call_does() -> None:
    assert _General(tone="warm").tone is _Tone.WARM
    assert _General(tone=_Tone.COOL).tone is _Tone.COOL
    for bad in ("hot", ["warm"]):
        try:
            _General(tone=bad)
        except Exception as exc:  # the engine's ValidationErrors
            assert type(exc).__name__ == "ValidationErrors", type(exc)
        else:
            raise AssertionError(f"{bad!r} was accepted")


def test_mutable_defaults_are_fresh_per_instance() -> None:
    first, second = _General(tone="warm"), _General(tone="warm")
    first.tags.append("x")
    first.meta["k"] = 1
    assert second.tags == [] and second.meta == {}
    assert first.tags is not second.tags and first.meta is not second.meta
    assert _copied_default_factory([]) is list
    assert _copied_default_factory({}) is dict
    nested = [[1]]
    copied = fresh_default(nested)
    assert copied == nested and copied[0] is not nested[0]
    factory = _copied_default_factory([1, 2])
    _assert_pinned_closure(factory, "copied default")
    made = factory()
    assert made == [1, 2] and made is not factory()


class _Containers(BaseModel):
    tones: list[_Tone]
    by_tone: dict[_Tone, int] = {}
    pairs: tuple[_Tone, ...] = ()


def test_container_coercers_are_pinned_closures() -> None:
    """The element coercers a container field reads through — the native
    init's class-level spec and the field validator both call them per
    element — are pinned closures: with ordinary cells a ``list[Tone]`` field
    read 30 % of control through the native init and 14 % through its
    validator."""
    validators = {spec[0]: spec[5] for spec in _Containers.__dhi_fast_fields__}
    for name in ("tones", "pairs"):
        spec = _cells(validators[name])["first"]
        _assert_pinned_closure(spec.container_coerce, f"{name} coercer")
    row = _Containers(tones=["warm"], by_tone={"cool": 2}, pairs=["cool"])
    assert row.tones == [_Tone.WARM] and row.pairs == (_Tone.COOL,)
    assert row.by_tone == {_Tone.COOL: 2}
