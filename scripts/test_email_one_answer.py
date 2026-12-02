"""One answer to "is this an email address", whichever surface is asked.

The platform has one address rule, ``hyperdjango.emailaddr.is_valid_email``. It
is a syntactic check of the addr-spec shape, anchored with ``\\Z`` so a trailing
newline cannot pass, and it is what ``EmailStr``, the form field and the model
field consult — because an address that reaches a sink malformed is a mail
header injection, a broken log line, or a ``Set-Cookie`` value with a newline
in it.

The validation engine's email surface did not consult it. Its answer was the
native SIMD address scanner alone, which is a prefilter: fast, byte-oriented,
and the thing that screens out non-strings, strings CPython cannot encode, and
control characters. About everything else it is deliberately permissive, so on
its own it accepted ``a b@c.co``, ``a@b..co``, ``a@-b.co``, ``a@[1.2.3.4]`` and
``a@b_c.co``, each of which the platform rule refuses. ``Email.validate`` and
``validate_emails_batch`` therefore said "yes, an address" about strings the
form field two modules away said "no" about.

The scanner is now the documented prefilter and the rule is the decision, on the
scalar path and both batch paths. Every disagreement ran one way — the scanner
accepted what the rule refused — so this narrows the answer to the rule's and
refuses nothing the rule would have taken, which is the property that makes a
prefilter sound.

This test proves three things over one corpus: the engine's scalar check, its
batch check and the platform rule give the SAME verdict for every string; the
prefilter is still sound (nothing it rejects is something the rule accepts); and
the batch that validates whole user dicts narrows its email field the same way,
so a user carrying ``a b@c.co`` is not an accepted user.

Reverting either narrowing fails the agreement checks for the permissive corpus.

Run: uv run hyper-test email_one_answer
"""

# hyper-test: unit

from hyperdjango.emailaddr import is_valid_email
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.batch import (
    validate_emails_batch,
    validate_users_batch,
)
from hyperdjango.validation.core.validator import Email, ValidationError, refuse_email

# Addresses the SIMD prefilter accepted on its own and the platform rule refuses.
# Each is a shape that reaches a sink wrong: a space splits an address in a
# header, an empty domain label is unroutable, an underscore is not a legal host
# character, a bracketed literal is an address-literal this platform does not
# take, and a trailing punctuation mark is the address plus something else.
PERMISSIVE: list[str] = [
    "a b@c.co",
    "a b @ c.co",
    "a@b..co",
    "a@-b.co",
    "a@b-.co",
    "a@b.co-",
    " a@b.co",
    "a@b.co ",
    "a()@b.co",
    'a"b@c.co',
    "a@[1.2.3.4]",
    "a@b.co;",
    "a@b.co<",
    "a@b_c.co",
    "a@b.c_o",
    "a,b@c.co",
    "a;b@c.co",
    "a:b@c.co",
    "a(b@c.co",
    "a[b@c.co",
    "a\\b@c.co",
    "é@b.co",
    "a@é.co",
]

# Addresses both have always taken, and shapes both have always refused. The
# corpus has to carry them or a check that simply rejected everything would pass.
ACCEPTED: list[str] = [
    "alice@example.com",
    "bob@test.org",
    "has@dot.co",
    "a.b+tag@sub.example.co.uk",
    "a!#$%&'*+/=?^_`{|}~-@b.co",
    "A@B.CO",
]

REFUSED: list[str] = [
    "",
    "invalid",
    "no-at-sign",
    "@nodomain",
    "trailing@.",
    "a@b",
    "a@b.co\n",
    "a\n@b.co",
    "a@b.co\r\n",
    "a@b\t.co",
    "a@b.co\x00",
    "a@b.co\x7f",
    "a" * 400 + "@b.co",
]

CORPUS: list[str] = PERMISSIVE + ACCEPTED + REFUSED


def _scalar_accepts(value: str) -> bool:
    try:
        Email.validate(value)
    except ValidationError:
        return False
    return True


def test_all_three_surfaces_agree_on_every_string() -> None:
    batch = validate_emails_batch(CORPUS).results
    disagreements: list[str] = []
    for value, batch_verdict in zip(CORPUS, batch, strict=True):
        rule = is_valid_email(value)
        scalar = _scalar_accepts(value)
        if not (rule == scalar == batch_verdict):
            disagreements.append(
                f"{value!r}: rule={rule} scalar={scalar} batch={batch_verdict}"
            )
    check(
        "agree.the rule, the scalar check and the batch check give one verdict",
        not disagreements,
        "; ".join(disagreements[:6]),
    )


def test_the_permissive_shapes_are_refused_everywhere() -> None:
    """Named separately so a revert says WHICH strings came back."""
    leaked = [value for value in PERMISSIVE if _scalar_accepts(value)]
    check(
        "narrow.the scalar check refuses what the prefilter waved through",
        not leaked,
        repr(leaked[:6]),
    )
    batch = validate_emails_batch(PERMISSIVE)
    check(
        "narrow.and so does the batch check",
        batch.valid_count == 0,
        repr([v for v, ok in zip(PERMISSIVE, batch.results, strict=True) if ok][:6]),
    )
    causes = {r.code for r in batch.reasons if r is not None}
    check(
        "narrow.each refusal names a cause",
        len(causes) >= 1 and all(r is not None for r in batch.reasons),
        repr(causes),
    )


def test_the_real_addresses_still_pass() -> None:
    batch = validate_emails_batch(ACCEPTED)
    check(
        "keep.every ordinary address is still accepted",
        batch.valid_count == len(ACCEPTED),
        repr([v for v, ok in zip(ACCEPTED, batch.results, strict=True) if not ok]),
    )
    check(
        "keep.and the scalar check agrees",
        all(_scalar_accepts(value) for value in ACCEPTED),
        repr([v for v in ACCEPTED if not _scalar_accepts(v)]),
    )


def test_the_prefilter_is_sound() -> None:
    """A prefilter may only ever reject what the rule would also reject.

    If the scanner refused something ``is_valid_email`` accepts, running the
    rule after it would be unreachable for that string and the two would be back
    to disagreeing — in the direction that silently loses valid addresses.
    """
    scanned = validate_emails_batch
    unsound: list[str] = []
    for value in CORPUS:
        if is_valid_email(value) and not scanned([value]).results[0]:
            unsound.append(value)
    check(
        "sound.nothing the prefilter rejects is an address the rule accepts",
        not unsound,
        repr(unsound[:6]),
    )


def test_a_user_dict_is_judged_by_the_same_rule() -> None:
    users = [
        {"name": "Alice", "email": "alice@example.com", "age": 30},
        {"name": "Space", "email": "a b@c.co", "age": 30},
        {"name": "Bracket", "email": "a@[1.2.3.4]", "age": 30},
        {"name": "Empty label", "email": "a@b..co", "age": 30},
    ]
    batch = validate_users_batch(users)
    check(
        "users.only the one with a real address is accepted",
        batch.results == [True, False, False, False],
        repr(batch.results),
    )
    check("users.and the count matches", batch.valid_count == 1, str(batch.valid_count))
    named = [r for r in batch.reasons[1:] if r is not None]
    check(
        "users.each rejected user names the field that broke",
        len(named) == 3
        and all("email" in r.message or "@" in r.message for r in named),
        repr([r.message for r in named]),
    )


def test_the_scalar_refusal_is_the_batch_refusal() -> None:
    """The shared-cause contract still holds after the narrowing."""
    mismatches = [
        f"{value!r}: {refuse_email(value)!r} vs {validate_emails_batch([value]).reasons[0]!r}"
        for value in CORPUS
        if refuse_email(value) != validate_emails_batch([value]).reasons[0]
    ]
    check(
        "cause.one item's refusal is the same object either way",
        not mismatches,
        "; ".join(mismatches[:4]),
    )


def main() -> bool:
    print("\n── one verdict ──")
    test_all_three_surfaces_agree_on_every_string()
    test_the_permissive_shapes_are_refused_everywhere()
    test_the_real_addresses_still_pass()

    print("\n── the prefilter's contract ──")
    test_the_prefilter_is_sound()

    print("\n── through the other surfaces ──")
    test_a_user_dict_is_judged_by_the_same_rule()
    test_the_scalar_refusal_is_the_batch_refusal()
    return finish()


if __name__ == "__main__":
    run_main(main)
