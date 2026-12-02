"""
High-performance batch validation API

Validates multiple items in single native FFI calls using SIMD vectorization.
Eliminates per-item Python↔Zig overhead for bulk operations.

Functions:
    validate_ints_batch      — SIMD parallel int range validation
    validate_strings_batch   — batch string length validation
    validate_emails_batch    — SIMD email format validation
    validate_users_batch     — batch dict validation with field specs
    validate_model_batch     — batch BaseModel validation using compiled specs
"""

from dataclasses import dataclass, field
from typing import Any

from hyperdjango._hyperdjango_native import (
    validate_batch_direct as _native_validate_batch_direct,
)
from hyperdjango._hyperdjango_native import (
    validate_email_batch as _native_validate_email_batch,
)
from hyperdjango._hyperdjango_native import (
    validate_int_batch_simd as _native_validate_int_batch_simd,
)
from hyperdjango._hyperdjango_native import (
    validate_model_batch as _native_validate_model_batch,
)
from hyperdjango._hyperdjango_native import (
    validate_string_length_batch as _native_validate_string_length_batch,
)
from hyperdjango.emailaddr import is_valid_email
from hyperdjango.validation.core.validator import (
    Refusal,
    RefusalCode,
    ValidationError,
    ValidationErrors,
    check_int_bounds,
    refuse_email,
    refuse_int,
    refuse_string_length,
)


@dataclass(slots=True)
class BatchValidationResult:
    """Result of batch validation.

    ``results`` is the per-item verdict and ``reasons`` is the same verdict with
    its cause: ``None`` where the item was accepted, and the :class:`Refusal`
    the scalar check would have raised where it was not. The two are the same
    answer at two widths — a bit for the caller that only sorts rows, and a
    named cause for the caller that has to report which row of a bulk insert was
    rejected and why. Before ``reasons`` existed there was nothing to report:
    "wrong type", "outside the 64-bit window", "could not be encoded" and
    "outside the declared bounds" all arrived as the same ``False``.
    """

    results: list[bool]
    valid_count: int
    total_count: int
    reasons: list[Refusal | None] = field(default_factory=list)
    invalid_count: int = field(init=False)

    def __post_init__(self):
        self.invalid_count = self.total_count - self.valid_count
        if not self.reasons:
            self.reasons = [None] * len(self.results)

    def first_refusal(self) -> Refusal | None:
        """The cause of the first rejected item, or None when all were accepted."""
        for reason in self.reasons:
            if reason is not None:
                return reason
        return None

    def is_all_valid(self) -> bool:
        return self.valid_count == self.total_count

    def get_valid_indices(self) -> list[int]:
        return [i for i, valid in enumerate(self.results) if valid]

    def get_invalid_indices(self) -> list[int]:
        return [i for i, valid in enumerate(self.results) if not valid]


def _name_causes(
    results: list[bool],
    valid_count: int,
    items: list,
    refuse,
    *bounds,
) -> list[Refusal | None]:
    """Name the cause of each rejected item, using the scalar check's own answer.

    Only the rejected items are re-examined, so an all-valid batch — the case the
    SIMD path exists for — pays one comparison and nothing else. The cause comes
    from the same ``refuse_*`` function the scalar entry point raises, so a batch
    can never report a different reason than a caller would get by checking that
    one item on its own.
    """
    reasons: list[Refusal | None] = [None] * len(results)
    if valid_count == len(results):
        return reasons
    for i, accepted in enumerate(results):
        if not accepted:
            reasons[i] = refuse(items[i], *bounds)
    return reasons


def _decide_emails(
    results: list[bool], valid_count: int, addresses: list[object]
) -> tuple[list[bool], int]:
    """Narrow a SIMD email pass to what the platform's address rule accepts.

    The native scanner is the PREFILTER — fast, byte-oriented, and the thing
    that screens out non-strings, un-encodable strings and control characters.
    It is deliberately permissive about everything else, so on its own it
    accepted ``a b@c.co``, ``a@b..co`` and ``a@[1.2.3.4]`` while ``EmailStr``,
    the form field and the model field all refused them. Running
    :func:`hyperdjango.emailaddr.is_valid_email` over what the scanner admitted
    makes this surface answer what those three answer.

    Only accepted items are re-examined, so a batch the scanner rejected outright
    pays nothing, and the rule can only ever take an item away — which is what
    keeps this a narrowing rather than a second opinion.
    """
    if valid_count == 0:
        return results, 0
    narrowed = list(results)
    for i, accepted in enumerate(results):
        if accepted and not is_valid_email(addresses[i]):
            narrowed[i] = False
            valid_count -= 1
    return narrowed, valid_count


def _refuse_user(
    user: dict[str, Any],
    name_min: int,
    name_max: int,
    age_min: int,
    age_max: int,
) -> Refusal | None:
    """The first field of a user dict that its spec refuses.

    The native call validates three fields in one pass and answers with one bit
    per user, so which field was wrong is not in the answer. Re-checking a
    rejected user field by field, with the same three scalar checks the spec
    names, recovers it.
    """
    for refusal in (
        refuse_string_length(user.get("name", ""), name_min, name_max),
        refuse_email(user.get("email", "")),
        refuse_int(user.get("age", 0), age_min, age_max),
    ):
        if refusal is not None:
            return refusal
    # The three field specs accept every field, so the native pass refused this
    # row for something the specs above do not describe — a missing key whose
    # default happens to pass, most likely. Say that rather than nothing.
    return Refusal(RefusalCode.FORMAT, "Row does not satisfy its field specs")


def validate_ints_batch(
    values: list[int],
    min_val: int,
    max_val: int,
) -> BatchValidationResult:
    """Validate a batch of integers against min/max bounds using SIMD.

    Single FFI call validates all N integers with 4-wide SIMD parallelism.

    Args:
        values: List of integers to validate
        min_val: Minimum allowed value (inclusive)
        max_val: Maximum allowed value (inclusive)

    Returns:
        BatchValidationResult with per-item results
    """
    check_int_bounds(min_val, max_val)
    if not values:
        return BatchValidationResult([], 0, 0)

    count = len(values)

    results, valid_count = _native_validate_int_batch_simd(values, min_val, max_val)
    return BatchValidationResult(
        results,
        valid_count,
        count,
        _name_causes(results, valid_count, values, refuse_int, min_val, max_val),
    )


def validate_strings_batch(
    strings: list[str],
    min_len: int,
    max_len: int,
) -> BatchValidationResult:
    """Validate a batch of string lengths in a single FFI call.

    Args:
        strings: List of strings to validate
        min_len: Minimum allowed length (inclusive)
        max_len: Maximum allowed length (inclusive)

    Returns:
        BatchValidationResult with per-item results
    """
    if not strings:
        return BatchValidationResult([], 0, 0)

    count = len(strings)

    results, valid_count = _native_validate_string_length_batch(
        strings, min_len, max_len
    )
    return BatchValidationResult(
        results,
        valid_count,
        count,
        _name_causes(
            results, valid_count, strings, refuse_string_length, min_len, max_len
        ),
    )


def validate_emails_batch(emails: list[str]) -> BatchValidationResult:
    """Validate a batch of email addresses.

    The 16-byte SIMD scanner is the prefilter and
    :func:`hyperdjango.emailaddr.is_valid_email` is the decision, so this
    answers exactly what every other email surface on the platform answers —
    see :func:`_decide_emails`.

    Args:
        emails: List of email addresses to validate

    Returns:
        BatchValidationResult with per-item results
    """
    if not emails:
        return BatchValidationResult([], 0, 0)

    count = len(emails)

    scanned, scanned_count = _native_validate_email_batch(emails)
    results, valid_count = _decide_emails(scanned, scanned_count, emails)
    return BatchValidationResult(
        results,
        valid_count,
        count,
        _name_causes(results, valid_count, emails, refuse_email),
    )


def validate_users_batch(
    users: list[dict[str, Any]],
    name_min: int = 1,
    name_max: int = 100,
    age_min: int = 18,
    age_max: int = 120,
) -> BatchValidationResult:
    """Validate a batch of user dicts in a single FFI call.

    Validates name (string length), email (format), and age (int range)
    for all N users in ONE native call.

    Args:
        users: List of dicts with 'name', 'email', 'age' keys
        name_min: Minimum name length
        name_max: Maximum name length
        age_min: Minimum age
        age_max: Maximum age

    Returns:
        BatchValidationResult with per-user results
    """
    if not users:
        return BatchValidationResult([], 0, 0)

    count = len(users)

    field_specs = {
        "name": ("string", name_min, name_max),
        "email": ("email",),
        "age": ("int", age_min, age_max),
    }
    scanned, scanned_count = _native_validate_batch_direct(users, field_specs)
    # The native pass validates the email field with the same permissive scanner
    # validate_emails_batch uses, so the same narrowing applies: a user the pass
    # accepted whose address the platform rule refuses is not an accepted user.
    results, valid_count = _decide_emails(
        scanned, scanned_count, [user.get("email", "") for user in users]
    )
    reasons: list[Refusal | None] = [None] * count
    if valid_count != count:
        for i, accepted in enumerate(results):
            if not accepted:
                reasons[i] = _refuse_user(
                    users[i], name_min, name_max, age_min, age_max
                )
    return BatchValidationResult(results, valid_count, count, reasons)


def validate_model_batch(
    data: list[dict[str, Any]],
    model_class: type,
) -> list[list | None]:
    """Validate a batch of dicts against a BaseModel's compiled specs.

    Uses the same compiled specs as init_model_full for consistent validation.
    Returns per-item error lists (None = valid, list = errors).

    Args:
        data: List of dicts to validate
        model_class: BaseModel subclass with compiled specs

    Returns:
        List of None (valid) or [(field, msg)] error tuples
    """
    if not data:
        return []

    # dynamic-attr: model_class is typed only as `type`; __dhi_compiled_specs__ exists on BaseModel subclasses but not arbitrary types
    compiled = getattr(model_class, "__dhi_compiled_specs__", None)
    # dynamic-attr: as above; the flag that the compiled specs are the WHOLE of what the class checks
    if compiled is not None and getattr(model_class, "__dhi_use_ultra_fast__", False):
        return _native_validate_model_batch(data, compiled)

    # Not a fallback, and not conditional on how the extension was built: the
    # compiled specs describe every field only when the class constructs on the
    # ultra-fast path. A class with a field only Python can check — a nested
    # model the specs leave to the Python step, a pattern, a field validator —
    # has specs that cover part of it, and running them alone would accept a row
    # the constructor refuses. Constructing each row is then the only statement
    # of what that model accepts, and it is the same statement __init__ makes.
    results = []
    for item in data:
        try:
            model_class(**item)
            results.append(None)
        except (ValidationError, ValidationErrors) as e:
            if isinstance(e, ValidationErrors):
                results.append([(err.field, err.message) for err in e.errors])
            else:
                results.append([(e.field, e.message)])
    return results


__all__ = [
    "BatchValidationResult",
    "Refusal",
    "RefusalCode",
    "validate_ints_batch",
    "validate_strings_batch",
    "validate_emails_batch",
    "validate_users_batch",
    "validate_model_batch",
]
