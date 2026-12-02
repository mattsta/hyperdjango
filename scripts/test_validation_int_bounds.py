"""Integer bounds hold for values and bounds that do not fit a 64-bit window.

Python integers are unbounded and a JSON body can carry an arbitrarily long
integer literal, so a bounded int field must not become unconstrained simply
because the value overflows the native validator's comparison window. Two
independent engines evaluate those bounds — the per-model validator behind
``init_model_full`` / ``validate_field`` / ``validate_model_batch``, and the
field-spec batch validator behind ``validate_users_batch`` — and both must
reach the same verdict.

The mirror case is the bound itself: a declared bound that cannot be
represented in the window the comparison runs in must be refused at class
creation, never silently truncated into a different constraint.

Run directly:  uv run python scripts/test_validation_int_bounds.py

# hyper-test: unit
"""

from typing import Annotated

from hyperdjango._hyperdjango_native import validate_field as native_validate_field

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.batch import validate_model_batch, validate_users_batch
from hyperdjango.validation.core.fields import Field
from hyperdjango.validation.core.model import BaseModel

# Values that overflow the signed 64-bit window the native comparisons use.
HUGE_POS = 10**30
HUGE_NEG = -(10**30)
INT64_MAX = 2**63 - 1
INT64_MIN = -(2**63)

# Constraint-tuple layout shared by compile_model_specs and validate_field:
# (type_code, strict, gt, ge, lt, le, multiple_of, min_length, max_length,
#  allow_inf_nan, format_code, strip_ws, to_lower, to_upper, nullable,
#  allow_control_chars)
_TYPE_CODE_INT = 1


def _int_constraints(
    gt: int | None = None,
    ge: int | None = None,
    lt: int | None = None,
    le: int | None = None,
    multiple_of: int | None = None,
) -> tuple[
    int,
    int,
    int | None,
    int | None,
    int | None,
    int | None,
    int | None,
    None,
    None,
    int,
    int,
    int,
    int,
    int,
    int,
    int,
]:
    # The trailing slot is the nullable flag; this helper builds non-nullable
    # int fields, so it is always 0.
    return (
        _TYPE_CODE_INT,
        0,
        gt,
        ge,
        lt,
        le,
        multiple_of,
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


class Ranged(BaseModel):
    n: Annotated[int, Field(ge=0, le=100)]


class LowerBounded(BaseModel):
    n: Annotated[int, Field(gt=-5)]


class UpperBounded(BaseModel):
    n: Annotated[int, Field(lt=5)]


class Divisible(BaseModel):
    n: Annotated[int, Field(multiple_of=3)]


class Unbounded(BaseModel):
    n: int


class Edged(BaseModel):
    n: Annotated[int, Field(ge=INT64_MIN, le=INT64_MAX)]


class Floaty(BaseModel):
    # A float field compares as f64, so a bound far outside the 64-bit integer
    # window is still representable and must remain usable.
    x: Annotated[float, Field(le=1e30)]


def _accepts(model: type[BaseModel], **kwargs: int | float) -> bool:
    try:
        model(**kwargs)
    except Exception:
        return False
    return True


# ── Values outside the 64-bit window ─────────────────────────────────────────


def test_ranged_rejects_both_directions() -> None:
    check("ge=0,le=100 accepts 50", _accepts(Ranged, n=50))
    check("ge=0,le=100 rejects 101", not _accepts(Ranged, n=101))
    check("ge=0,le=100 rejects 10**30", not _accepts(Ranged, n=HUGE_POS))
    check("ge=0,le=100 rejects -(10**30)", not _accepts(Ranged, n=HUGE_NEG))
    # One past each end of the window: the first values PyLong_AsLong refuses.
    check("ge=0,le=100 rejects 2**63", not _accepts(Ranged, n=2**63))
    check("ge=0,le=100 rejects -(2**63)-1", not _accepts(Ranged, n=-(2**63) - 1))


def test_lower_bound_only() -> None:
    check("gt=-5 rejects -(10**30)", not _accepts(LowerBounded, n=HUGE_NEG))
    # No upper bound is declared, so a huge positive value is genuinely allowed.
    check("gt=-5 accepts 10**30", _accepts(LowerBounded, n=HUGE_POS))


def test_upper_bound_only() -> None:
    check("lt=5 rejects 10**30", not _accepts(UpperBounded, n=HUGE_POS))
    check("lt=5 accepts -(10**30)", _accepts(UpperBounded, n=HUGE_NEG))


def test_multiple_of_cannot_be_waived() -> None:
    # Divisibility is undecidable on a value that does not fit the window, so
    # it must fail rather than pass unchecked.
    check("multiple_of=3 rejects 10**30", not _accepts(Divisible, n=HUGE_POS))
    check("multiple_of=3 rejects -(10**30)", not _accepts(Divisible, n=HUGE_NEG))
    check("multiple_of=3 accepts 9", _accepts(Divisible, n=9))


def test_unbounded_field_still_accepts_huge_ints() -> None:
    check("plain int accepts 10**30", _accepts(Unbounded, n=HUGE_POS))
    check("plain int accepts -(10**30)", _accepts(Unbounded, n=HUGE_NEG))


def test_exact_window_edges() -> None:
    check("le=INT64_MAX accepts INT64_MAX", _accepts(Edged, n=INT64_MAX))
    check("ge=INT64_MIN accepts INT64_MIN", _accepts(Edged, n=INT64_MIN))
    check("le=INT64_MAX rejects INT64_MAX+1", not _accepts(Edged, n=INT64_MAX + 1))
    check("ge=INT64_MIN rejects INT64_MIN-1", not _accepts(Edged, n=INT64_MIN - 1))


def test_float_field_keeps_wide_bound() -> None:
    check("float le=1e30 accepts 1e20", _accepts(Floaty, x=1e20))
    check("float le=1e30 rejects 1e31", not _accepts(Floaty, x=1e31))


def test_no_pending_exception_after_rejection() -> None:
    # An OverflowError left pending by the rejection path would surface on the
    # next native call as SystemError, not as a clean validation result.
    check("rejection is clean", not _accepts(Ranged, n=HUGE_POS))
    check("next construction still works", _accepts(Ranged, n=7))


# ── Both engines agree ───────────────────────────────────────────────────────


def test_model_batch_engine_agrees() -> None:
    rows = [{"n": 50}, {"n": 101}, {"n": HUGE_POS}, {"n": HUGE_NEG}]
    results = validate_model_batch(rows, Ranged)
    check("batch accepts 50", results[0] is None)
    check("batch rejects 101", results[1] is not None)
    check("batch rejects 10**30", results[2] is not None)
    check("batch rejects -(10**30)", results[3] is not None)


def test_field_spec_batch_engine_agrees() -> None:
    users = [
        {"name": "A", "email": "a@b.com", "age": 25},
        {"name": "B", "email": "b@b.com", "age": HUGE_POS},
        {"name": "C", "email": "c@b.com", "age": HUGE_NEG},
        {"name": "D", "email": "d@b.com", "age": 2**63},
    ]
    result = validate_users_batch(users)
    check(
        "field-spec batch matches the model engine",
        result.results == [True, False, False, False],
        f"got {result.results}",
    )


def test_validate_field_entry_point_agrees() -> None:
    cons = _int_constraints(ge=0, le=100)

    def rejected(value: int) -> bool:
        try:
            native_validate_field(value, "n", cons)
        except ValueError:
            return True
        return False

    check("validate_field rejects 10**30", rejected(HUGE_POS))
    check("validate_field rejects -(10**30)", rejected(HUGE_NEG))
    check("validate_field accepts 50", native_validate_field(50, "n", cons) == 50)


# ── Bounds outside the window are refused, not truncated ─────────────────────


def _class_creation_error(**field_kwargs: int) -> str:
    try:

        class _Probe(BaseModel):
            n: Annotated[int, Field(**field_kwargs)]

    except ValueError as exc:
        return str(exc)
    except Exception as exc:
        return f"UNEXPECTED {type(exc).__name__}: {exc}"
    return ""


def test_wide_bound_raises_at_class_creation() -> None:
    for name, kwargs in (
        ("le", {"le": 2**70}),
        ("ge", {"ge": -(2**70)}),
        ("lt", {"lt": 2**70}),
        ("gt", {"gt": -(2**70)}),
        ("multiple_of", {"multiple_of": 2**70}),
    ):
        message = _class_creation_error(**kwargs)
        check(
            f"{name} bound wider than the window raises ValueError",
            message.startswith("n: ") and name in message,
            f"got {message!r}",
        )


def test_wide_length_bound_raises_at_class_creation() -> None:
    try:

        class _Probe(BaseModel):
            s: Annotated[str, Field(max_length=2**70)]

        message = ""
    except ValueError as exc:
        message = str(exc)
    check(
        "max_length wider than the window raises ValueError",
        "max_length" in message,
        f"got {message!r}",
    )


def test_representable_bound_still_compiles() -> None:
    check("le=INT64_MAX compiles", _accepts(Edged, n=0))
    check("float bound compiles", _accepts(Floaty, x=0.0))


_TESTS = [
    test_ranged_rejects_both_directions,
    test_lower_bound_only,
    test_upper_bound_only,
    test_multiple_of_cannot_be_waived,
    test_unbounded_field_still_accepts_huge_ints,
    test_exact_window_edges,
    test_float_field_keeps_wide_bound,
    test_no_pending_exception_after_rejection,
    test_model_batch_engine_agrees,
    test_field_spec_batch_engine_agrees,
    test_validate_field_entry_point_agrees,
    test_wide_bound_raises_at_class_creation,
    test_wide_length_bound_raises_at_class_creation,
    test_representable_bound_still_compiles,
]


def main() -> bool:
    for fn in _TESTS:
        fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
