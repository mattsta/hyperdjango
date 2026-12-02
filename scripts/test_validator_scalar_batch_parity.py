"""One question, one answer — whether it is asked about a value or about a list.

For int range, string length and email there were two entry points: a scalar one
and a batch one. They answered the same question with different KINDS of answer
and, for some inputs, with different answers.

The kinds differed because the scalar path let the FFI conversion raise and the
batch path caught everything. ``10**30`` was an ``OverflowError`` to one and
``False`` to the other; ``'x'`` and ``None`` were a ``TypeError`` to one and
``False`` to the other; a string carrying a lone surrogate was a
``UnicodeEncodeError`` to one and ``True`` to the other. None of those are
``ValidationError``, so a caller who had handled the platform's validation error
still crashed, and the crash named a C conversion rather than the value.

The answers differed for a plainer reason: the scalar length check measured
UTF-8 BYTES and the batch one measures CODE POINTS. A three-character Japanese
name was too long for a ``max_len`` of 5 on one path and comfortably short on the
other — while the refusal the scalar path printed said "String length 3 must be
<= 5", reporting a code-point length it had not decided on. The compiled model
validator counts code points and so does ``varchar(N)``, so the scalar check was
the only thing in the platform counting bytes.

A scalar check is now DEFINED as the batch check applied to one item, and both
get their cause from one ``refuse_*`` function. Agreement is not a property two
implementations were made to have; there is one implementation.

Every check below asks both entry points about the same value and asserts they
agree — on the verdict, and on the sentence that explains a refusal. The leak
checks assert the scalar path raises ``ValidationError`` and nothing else for
inputs that used to escape as ``TypeError``, ``OverflowError`` or
``UnicodeEncodeError``. Reverting the length check to bytes fails the CJK and
accented-Latin parity checks; reverting the representability screen fails the
leak checks; reverting the shared cause fails the message-agreement checks.

# hyper-test: unit
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.batch import (
    validate_emails_batch,
    validate_ints_batch,
    validate_strings_batch,
    validate_users_batch,
)
from hyperdjango.validation.core.validator import (
    BoundedInt,
    BoundedString,
    Email,
    Refusal,
    RefusalCode,
    ValidationError,
    refuse_email,
    refuse_int,
    refuse_string_length,
)

# A str CPython cannot encode to UTF-8. These reach the validators from URL path
# segments decoded with surrogateescape, from os.fsdecode'd filenames and from
# stdlib json.loads.
_SURROGATE = "a\ud800b"


def _scalar(fn, *args) -> tuple[bool, str, str]:
    """Ask a scalar check about one value.

    Returns (accepted, message, leaked_exception_name). A leak is any exception
    that is not ``ValidationError`` — the whole point of a validation facade is
    that a caller has exactly one type to handle.
    """
    try:
        fn(*args)
        return True, "", ""
    except ValidationError as exc:
        return False, exc.message, ""
    # blind-except: this helper exists to CATCH the leak and name it, so the
    # check below can assert on it; re-raising would hide what it is testing.
    except Exception as exc:
        return False, str(exc), type(exc).__name__


def _batch(fn, *args):
    """Ask a batch check about a one-item list.

    Returns (result, leaked_exception_name). A batch check exists so a caller
    can sort a list without handling an exception per item, so ANY exception
    from a value it was handed is a leak — and a leak here is what stops the
    parity checks below from even running, which is why it is caught and named
    rather than allowed to end the file.
    """
    try:
        return fn(*args), ""
    # blind-except: this helper exists to CATCH the leak and name it, so the
    # check below can assert on it; re-raising would hide what it is testing.
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"


def _assert_parity(
    label, accepted_scalar, message, leak, batch, batch_leak, expect_accept
):
    check(
        f"{label}.the scalar path raises only ValidationError",
        leak == "",
        f"leaked {leak}: {message}",
    )
    check(
        f"{label}.the batch path answers without raising",
        batch_leak == "",
        f"leaked {batch_leak}",
    )
    if batch is None:
        return
    check(
        f"{label}.scalar and batch agree on the verdict",
        accepted_scalar == batch.results[0],
        f"scalar={accepted_scalar} batch={batch.results[0]}",
    )
    check(
        f"{label}.the verdict is the documented one",
        batch.results[0] is expect_accept,
        f"got {batch.results[0]}, expected {expect_accept}",
    )
    if expect_accept:
        check(
            f"{label}.an accepted value carries no cause",
            batch.reasons[0] is None,
            repr(batch.reasons[0]),
        )
    else:
        reason = batch.reasons[0]
        check(
            f"{label}.a refused value carries a named cause",
            isinstance(reason, Refusal),
            repr(reason),
        )
        if isinstance(reason, Refusal):
            check(
                f"{label}.both paths give the same sentence",
                reason.message == message,
                f"batch={reason.message!r} scalar={message!r}",
            )


# ── int range ─────────────────────────────────────────────────────────────


def test_int_parity() -> None:
    cases = [
        ("int.in range", 5, True, None),
        ("int.bool is an int", True, True, None),
        ("int.above the bound", 200, False, RefusalCode.OUT_OF_RANGE),
        ("int.below the bound", -1, False, RefusalCode.OUT_OF_RANGE),
        ("int.a float is not an int", 1.5, False, RefusalCode.WRONG_TYPE),
        ("int.a str is not an int", "x", False, RefusalCode.WRONG_TYPE),
        ("int.None is not an int", None, False, RefusalCode.WRONG_TYPE),
        ("int.beyond i64", 10**30, False, RefusalCode.NOT_REPRESENTABLE),
        ("int.below -i64", -(10**30), False, RefusalCode.NOT_REPRESENTABLE),
    ]
    for label, value, expect_accept, code in cases:
        accepted, message, leak = _scalar(BoundedInt(0, 100).validate, value)
        batch, batch_leak = _batch(validate_ints_batch, [value], 0, 100)
        _assert_parity(label, accepted, message, leak, batch, batch_leak, expect_accept)
        if batch is not None and code is not None and batch.reasons[0] is not None:
            check(
                f"{label}.the cause is named, not collapsed to False",
                batch.reasons[0].code is code,
                repr(batch.reasons[0].code),
            )


def test_a_bound_that_cannot_be_expressed_is_an_error_about_the_bound() -> None:
    """An out-of-window BOUND is a broken declaration, not a refused value."""
    raised = ""
    try:
        BoundedInt(0, 2**70)
    except ValueError as exc:
        raised = str(exc)
    check(
        "bound.a bound outside the 64-bit window is refused by name",
        "64-bit" in raised and "2" in raised,
        repr(raised),
    )
    raised = ""
    try:
        validate_ints_batch([5], 0, 2**70)
    except ValueError as exc:
        raised = str(exc)
    check(
        "bound.and the batch path refuses it the same way",
        "64-bit" in raised,
        repr(raised),
    )


# ── string length ─────────────────────────────────────────────────────────


def test_string_length_parity() -> None:
    cases = [
        ("len.within bounds", "abc", True, None),
        ("len.too long", "abcdef", False, RefusalCode.LENGTH),
        ("len.too short", "", False, RefusalCode.LENGTH),
        ("len.None is not a str", None, False, RefusalCode.WRONG_TYPE),
        ("len.an int is not a str", 5, False, RefusalCode.WRONG_TYPE),
        # The disagreement itself: three code points, nine UTF-8 bytes. The
        # byte-counting scalar check called this too long for max_len=5 while
        # the batch check, the compiled model validator and varchar(5) all
        # accept it.
        ("len.three CJK characters fit a max of five", "日本語", True, None),
        ("len.five accented characters fit a max of five", "héllo", True, None),
        # Length is a code-point question, so it is answerable for a string that
        # cannot be encoded at all — the scalar path used to raise here.
        ("len.a lone surrogate is measurable", _SURROGATE, True, None),
    ]
    for label, value, expect_accept, code in cases:
        accepted, message, leak = _scalar(BoundedString(1, 5).validate, value)
        batch, batch_leak = _batch(validate_strings_batch, [value], 1, 5)
        _assert_parity(label, accepted, message, leak, batch, batch_leak, expect_accept)
        if batch is not None and code is not None and batch.reasons[0] is not None:
            check(
                f"{label}.the cause is named",
                batch.reasons[0].code is code,
                repr(batch.reasons[0].code),
            )


def test_the_refusal_message_matches_the_length_that_was_judged() -> None:
    """The sentence a refusal prints reports the length the decision used.

    The byte-counting check refused a three-character Japanese name with
    "String length 3 must be <= 5" — a sentence that disproves its own verdict.
    """
    refusal = refuse_string_length("日本語abc", 1, 5)
    check(
        "message.the refusal names the code-point length",
        refusal is not None and refusal.message == "String length 6 must be <= 5",
        repr(refusal),
    )


# ── email ─────────────────────────────────────────────────────────────────


def test_email_parity() -> None:
    cases = [
        ("mail.an ordinary address", "x@y.zz", True, None),
        ("mail.empty", "", False, RefusalCode.FORMAT),
        ("mail.None is not a str", None, False, RefusalCode.WRONG_TYPE),
        ("mail.an int is not a str", 5, False, RefusalCode.WRONG_TYPE),
        # An address is a format question and a format question needs the bytes,
        # so a lone surrogate is refused here where a length question accepts it.
        (
            "mail.a lone surrogate cannot be an address",
            _SURROGATE + "@b.co",
            False,
            RefusalCode.NOT_REPRESENTABLE,
        ),
    ]
    for label, value, expect_accept, code in cases:
        accepted, message, leak = _scalar(Email.validate, value)
        batch, batch_leak = _batch(validate_emails_batch, [value])
        _assert_parity(label, accepted, message, leak, batch, batch_leak, expect_accept)
        if batch is not None and code is not None and batch.reasons[0] is not None:
            check(
                f"{label}.the cause is named",
                batch.reasons[0].code is code,
                repr(batch.reasons[0].code),
            )


# ── a whole batch, not one item at a time ─────────────────────────────────


def test_a_mixed_batch_names_every_cause() -> None:
    """A batch of many keeps per-item parity, and an accepted item costs nothing."""
    values = [5, 200, "x", 10**30, 50]
    batch = validate_ints_batch(values, 0, 100)
    check(
        "mixed.verdicts",
        batch.results == [True, False, False, False, True],
        repr(batch.results),
    )
    check("mixed.valid_count", batch.valid_count == 2, str(batch.valid_count))
    check("mixed.invalid_count", batch.invalid_count == 3, str(batch.invalid_count))
    codes = [None if r is None else r.code for r in batch.reasons]
    check(
        "mixed.each rejected item names its own cause",
        codes
        == [
            None,
            RefusalCode.OUT_OF_RANGE,
            RefusalCode.WRONG_TYPE,
            RefusalCode.NOT_REPRESENTABLE,
            None,
        ],
        repr(codes),
    )
    for i, value in enumerate(values):
        scalar_refusal = refuse_int(value, 0, 100)
        check(
            f"mixed.item {i} matches the scalar answer exactly",
            scalar_refusal == batch.reasons[i],
            f"{scalar_refusal!r} != {batch.reasons[i]!r}",
        )
    check(
        "mixed.first_refusal reports the first cause",
        batch.first_refusal() == batch.reasons[1],
        repr(batch.first_refusal()),
    )


def test_an_all_valid_batch_carries_no_causes() -> None:
    batch = validate_strings_batch(["a", "bb", "ccc"], 1, 5)
    check(
        "clean.all accepted", batch.results == [True, True, True], repr(batch.results)
    )
    check("clean.no causes", batch.reasons == [None, None, None], repr(batch.reasons))
    check("clean.first_refusal is None", batch.first_refusal() is None, "")


def test_a_rejected_user_names_the_field_that_broke() -> None:
    """The three-field native pass answers with one bit; the cause is recovered."""
    users = [
        {"name": "Alice", "email": "alice@example.com", "age": 25},
        {"name": "", "email": "alice@example.com", "age": 25},
        {"name": "Bob", "email": "not-an-address", "age": 25},
        {"name": "Carol", "email": "carol@example.com", "age": 5},
    ]
    batch = validate_users_batch(users)
    check(
        "user.verdicts",
        batch.results == [True, False, False, False],
        repr(batch.results),
    )
    codes = [None if r is None else r.code for r in batch.reasons]
    check(
        "user.the failing field's own cause is reported",
        codes
        == [None, RefusalCode.LENGTH, RefusalCode.FORMAT, RefusalCode.OUT_OF_RANGE],
        repr(codes),
    )
    check(
        "user.and it is the same sentence the scalar check gives",
        batch.reasons[3] == refuse_int(5, 18, 120),
        repr(batch.reasons[3]),
    )


def test_the_empty_batch() -> None:
    for batch in (
        validate_ints_batch([], 0, 10),
        validate_strings_batch([], 0, 10),
        validate_emails_batch([]),
        validate_users_batch([]),
    ):
        check("empty.no results", batch.results == [], repr(batch.results))
        check("empty.no causes", batch.reasons == [], repr(batch.reasons))


def test_the_refusal_functions_are_the_one_answer() -> None:
    """The scalar classes hold no rule of their own — they raise what refuse_* returns."""
    check(
        "one.BoundedString defers to refuse_string_length",
        refuse_string_length("abcdef", 1, 5)
        == Refusal(RefusalCode.LENGTH, "String length 6 must be <= 5"),
        repr(refuse_string_length("abcdef", 1, 5)),
    )
    check(
        "one.refuse_email accepts what the batch accepts",
        refuse_email("x@y.zz") is None,
        repr(refuse_email("x@y.zz")),
    )


def main() -> bool:
    print("\n── int range ──")
    test_int_parity()
    test_a_bound_that_cannot_be_expressed_is_an_error_about_the_bound()
    print("\n── string length ──")
    test_string_length_parity()
    test_the_refusal_message_matches_the_length_that_was_judged()
    print("\n── email ──")
    test_email_parity()
    print("\n── whole batches ──")
    test_a_mixed_batch_names_every_cause()
    test_an_all_valid_batch_carries_no_causes()
    test_a_rejected_user_names_the_field_that_broke()
    test_the_empty_batch()
    test_the_refusal_functions_are_the_one_answer()
    return finish()


if __name__ == "__main__":
    run_main(main)
