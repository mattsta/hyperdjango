"""Core validation classes, and the one place a scalar check gets its answer.

There is one check per question here, and a caller may ask it about one value or
about a list of them. Those two ways of asking used to be two implementations
with two kinds of answer: the scalar entry points let the FFI conversion raise —
``TypeError`` for a wrong type, ``OverflowError`` for an int outside the 64-bit
window, ``UnicodeEncodeError`` for a string CPython cannot encode — while the
batch entry points caught everything and returned ``False``. They also disagreed
about the answer itself: the scalar length check measured UTF-8 BYTES and the
batch one measures CODE POINTS, so a three-character Japanese name was too long
for one and comfortably short for the other.

A scalar check is now defined AS the batch check applied to one item. The two
cannot disagree, not because their implementations were made to match but
because there is only one. ``refuse_int``, ``refuse_string_length`` and
``refuse_email`` are that one shared answer: ``None`` when the value is accepted,
a :class:`Refusal` naming the cause when it is not. ``BoundedInt`` and its
siblings raise that refusal as a ``ValidationError``; ``batch.py`` reports it
per item. Code points is the direction the disagreement was resolved in, because
it is what the model validator already counts, what ``varchar(N)`` counts, and
what the scalar check's own error message already reported while deciding on
something else.
"""

import math
from dataclasses import dataclass
from decimal import Decimal

from hyperdjango._hyperdjango_native import (
    validate_email_batch as _native_validate_email_batch,
)
from hyperdjango._hyperdjango_native import (
    validate_int_batch_simd as _native_validate_int_batch_simd,
)
from hyperdjango._hyperdjango_native import (
    validate_string_length_batch as _native_validate_string_length_batch,
)
from hyperdjango.emailaddr import is_valid_email
from hyperdjango.enums import Enum


class ValidationError(Exception):
    """Single validation error"""

    def __init__(self, field: str, message: str):
        self.field = field
        self.message = message
        super().__init__(f"{field}: {message}")


class ValidationErrors(Exception):
    """Multiple validation errors"""

    def __init__(self, errors: list[ValidationError]):
        self.errors = errors
        msg = "Validation failed:\n" + "\n".join(str(e) for e in errors)
        super().__init__(msg)


class RefusalCode(Enum):
    """Why a value was not accepted.

    The batch validators answer with one bit per item, which collapses four
    distinct causes — the value is the wrong type, the value is outside the
    machine window the check is expressed in, the value cannot be encoded at
    all, the value is legitimately outside the declared bounds — into a single
    ``False``. A caller reporting which row of a bulk insert was rejected cannot
    say anything useful with that. These are the four, named.
    """

    WRONG_TYPE = "wrong_type"
    NOT_REPRESENTABLE = "not_representable"
    OUT_OF_RANGE = "out_of_range"
    LENGTH = "length"
    FORMAT = "format"


@dataclass(frozen=True, slots=True)
class Refusal:
    """One check's refusal of one value: the cause, and the sentence for a human.

    This is the single answer shape. The scalar entry points raise ``message``
    as a ``ValidationError``; the batch entry points carry the whole object in
    their per-item ``reasons``. Neither invents its own wording, so a value
    refused by one is refused by the other for the same stated reason.
    """

    code: RefusalCode
    message: str


# The window the native checks are expressed in. A Python int outside it cannot
# be compared against a bound at all, which is a different thing from being
# outside that bound — and the two now say so differently.
_I64_MIN = -(2**63)
_I64_MAX = 2**63 - 1


def check_int_bounds(min_val: int, max_val: int) -> None:
    """Refuse a BOUND that cannot be expressed, rather than letting FFI raise.

    A value outside the 64-bit window is a refusal of that value. A BOUND
    outside it is a broken declaration — nothing the check can be run against —
    so it is an error at the point the check is set up, with a message naming
    the bound, instead of an ``OverflowError`` from a conversion three layers
    down that names neither.
    """
    if not _I64_MIN <= min_val <= _I64_MAX or not _I64_MAX >= max_val >= _I64_MIN:
        raise ValueError(
            f"Integer bounds must fit a signed 64-bit integer; "
            f"got min={min_val}, max={max_val}"
        )


def refuse_int(value: object, min_val: int, max_val: int) -> Refusal | None:
    """The one answer to "is this an integer within these bounds".

    The decision is the native batch check applied to one item, so a value
    cannot be accepted here and rejected in a batch, or the reverse. Everything
    below the decision exists only to NAME the cause the batch's single bit
    cannot carry.
    """
    check_int_bounds(min_val, max_val)
    accepted, _ = _native_validate_int_batch_simd([value], min_val, max_val)
    if accepted[0]:
        return None
    if not isinstance(value, int):
        return Refusal(
            RefusalCode.WRONG_TYPE, f"Expected int, got {type(value).__name__}"
        )
    if not _I64_MIN <= value <= _I64_MAX:
        return Refusal(
            RefusalCode.NOT_REPRESENTABLE,
            f"Value {value} does not fit a signed 64-bit integer",
        )
    if value < min_val:
        return Refusal(RefusalCode.OUT_OF_RANGE, f"Value {value} must be >= {min_val}")
    return Refusal(RefusalCode.OUT_OF_RANGE, f"Value {value} must be <= {max_val}")


def refuse_string_length(value: object, min_len: int, max_len: int) -> Refusal | None:
    """The one answer to "is this string's length within these bounds".

    Length is counted in CODE POINTS, which is what the native batch check
    counts, what the compiled model validator counts, and what a ``varchar(N)``
    column counts. It is also what the message below has always reported. The
    scalar check used to decide on UTF-8 BYTES instead, so a three-character
    Japanese name failed a ``max_len`` of 5 and was told "String length 3 must
    be <= 5".

    Counting code points also means a string carrying a lone surrogate is
    measurable, and therefore answerable, rather than raising out of an encode
    the question never needed.
    """
    accepted, _ = _native_validate_string_length_batch([value], min_len, max_len)
    if accepted[0]:
        return None
    if not isinstance(value, str):
        return Refusal(
            RefusalCode.WRONG_TYPE, f"Expected str, got {type(value).__name__}"
        )
    length = len(value)
    if length < min_len:
        return Refusal(
            RefusalCode.LENGTH, f"String length {length} must be >= {min_len}"
        )
    return Refusal(RefusalCode.LENGTH, f"String length {length} must be <= {max_len}")


def refuse_email(value: object) -> Refusal | None:
    """The one answer to "is this an email address", for one value.

    Two stages, and only the second decides. The SIMD address scanner runs
    first: it is fast, it works on bytes, and it is what screens out the inputs
    that are not addresses in any sense — a non-str, a string CPython cannot
    encode, a string carrying a control character. It is also deliberately
    permissive, and on its own it accepted things no sink would tolerate
    (``a b@c.co``, ``a@b..co``, ``a@[1.2.3.4]``), which is why it is a
    PREFILTER and not the answer.

    The answer is :func:`hyperdjango.emailaddr.is_valid_email`, the platform's
    one address rule, which ``EmailStr``, the form field and the model field
    already consult. It used to be skipped here, so this surface and those three
    disagreed about the same string. Every disagreement ran the same way — the
    scanner accepted what the rule refused — so running the rule after the
    scanner narrows the answer to the rule's and rejects nothing the rule would
    have taken.
    """
    accepted, _ = _native_validate_email_batch([value])
    if accepted[0]:
        # The prefilter admits only str, so the rule is never handed anything else.
        if is_valid_email(value):
            return None
        return Refusal(RefusalCode.FORMAT, f"Invalid email address: '{value}'")
    if not isinstance(value, str):
        return Refusal(
            RefusalCode.WRONG_TYPE, f"Expected str, got {type(value).__name__}"
        )
    if not value:
        return Refusal(RefusalCode.FORMAT, "Email cannot be empty")
    if not value.isascii():
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            return Refusal(
                RefusalCode.NOT_REPRESENTABLE,
                "Email address contains a character that cannot be encoded",
            )
    return Refusal(RefusalCode.FORMAT, f"Invalid email address: '{value}'")


def refuse_number(
    value: object,
    *,
    ge: int | None = None,
    abs_lt: int | None = None,
    max_places: int | None = None,
) -> Refusal | None:
    """The one answer to "is this a finite number within these bounds".

    Accepts ``int`` (never ``bool``, which is an ``int`` that means something
    else), ``float`` and ``Decimal``. Refuses, each by name:

    - any other type (``WRONG_TYPE``) — a string of digits is a caller's parse
      that has not happened yet, not a number;
    - NaN and the infinities (``NOT_REPRESENTABLE``) — none of them is a
      quantity, and each one poisons every sum it is added to: NaN compares
      false against every bound, so a total that has absorbed one can never
      again be compared to a limit;
    - a value below ``ge``, or whose magnitude is not below ``abs_lt``
      (``OUT_OF_RANGE``);
    - a ``Decimal`` with more than ``max_places`` digits after the point
      (``NOT_REPRESENTABLE``) — a column with a fixed scale cannot hold it
      exactly, and rounding it silently would be a different number.

    Bounds are integers so the comparison is exact against all three types.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return Refusal(
            RefusalCode.WRONG_TYPE, f"Expected a number, got {type(value).__name__}"
        )
    if isinstance(value, float):
        if not math.isfinite(value):
            return Refusal(
                RefusalCode.NOT_REPRESENTABLE, f"Value {value!r} is not finite"
            )
    elif isinstance(value, Decimal):
        if not value.is_finite():
            return Refusal(
                RefusalCode.NOT_REPRESENTABLE, f"Value {value} is not finite"
            )
        exponent = value.as_tuple().exponent
        if (
            max_places is not None
            and isinstance(exponent, int)
            and -exponent > max_places
        ):
            return Refusal(
                RefusalCode.NOT_REPRESENTABLE,
                f"Value {value} has more than {max_places} decimal places",
            )
    if ge is not None and value < ge:
        return Refusal(RefusalCode.OUT_OF_RANGE, f"Value {value!r} must be >= {ge}")
    if abs_lt is not None and not -abs_lt < value < abs_lt:
        return Refusal(
            RefusalCode.OUT_OF_RANGE,
            f"Value {value!r} must be strictly between -{abs_lt} and {abs_lt}",
        )
    return None


class BoundedInt:
    """Integer with bounds validation — the scalar face of ``refuse_int``."""

    def __init__(self, min_val: int, max_val: int):
        check_int_bounds(min_val, max_val)
        self.min_val = min_val
        self.max_val = max_val

    def validate(self, value: int) -> int:
        refusal = refuse_int(value, self.min_val, self.max_val)
        if refusal is not None:
            raise ValidationError("value", refusal.message)
        return value

    def __call__(self, value: int) -> int:
        return self.validate(value)


class BoundedString:
    """String with length bounds — the scalar face of ``refuse_string_length``."""

    def __init__(self, min_len: int, max_len: int):
        self.min_len = min_len
        self.max_len = max_len

    def validate(self, value: str) -> str:
        refusal = refuse_string_length(value, self.min_len, self.max_len)
        if refusal is not None:
            raise ValidationError("value", refusal.message)
        return value

    def __call__(self, value: str) -> str:
        return self.validate(value)


class Email:
    """Email validation — the scalar face of ``refuse_email``.

    It holds no rule of its own, so it answers exactly what
    :func:`hyperdjango.emailaddr.is_valid_email` answers, which is what every
    other email surface on the platform answers.
    """

    @classmethod
    def validate(cls, value: str) -> str:
        refusal = refuse_email(value)
        if refusal is not None:
            raise ValidationError("email", refusal.message)
        return value

    def __call__(self, value: str) -> str:
        return Email.validate(value)


# Validation failures escaping to the boundary are client errors (safe to echo),
# and both map to 400 — the framework's one status for "the server understood
# the request and rejected its content" (see hyperdjango/exceptions.py for the
# rule). These two types are the SAME failure: ValidationErrors is the plural of
# ValidationError, so a status that differed between them would make the code a
# client sees depend on how many fields happened to be wrong.
from hyperdjango.exceptions import register_exception_status as _register_exc_status


def errors_by_field(exc: BaseException) -> dict[str, list[str]]:
    """A validation failure as the body's ``errors`` map: field → its messages.

    The framework has one error body — ``{"detail", "status", "errors"}`` — and
    this is its ``errors`` for a failure of the validation engine, wherever it
    surfaced: a request body refused before dispatch, or a write refused at
    ``save()``/``update()``/``loaddata``/the admin. A field can fail more than
    one constraint, hence a LIST of messages per name. ``ValidationErrors``
    carries every failing field of one validation pass; a lone
    ``ValidationError`` is the single-failure case.
    """
    failures = exc.errors if isinstance(exc, ValidationErrors) else (exc,)
    errors: dict[str, list[str]] = {}
    for failure in failures:
        if isinstance(failure, ValidationError):
            errors.setdefault(failure.field, []).append(failure.message)
    return errors


_register_exc_status(ValidationError, 400, safe_detail=True, errors=errors_by_field)
_register_exc_status(ValidationErrors, 400, safe_detail=True, errors=errors_by_field)
