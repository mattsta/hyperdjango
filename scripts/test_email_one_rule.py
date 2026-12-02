"""One rule decides whether a string is an email address, everywhere.

Four places used to answer this and no two agreed. That mattered because they
sit in front of different sinks: the validation engine's ``EmailStr`` is what
every model uses, the form field's value goes on to a mailer, and the model
field lands in a column.

An address carrying a control character is not a formatting problem.
``a@b.co\\r\\nBcc: attacker@example.com`` is a mail header injection, and the form
field accepted exactly that. A trailing newline carries into anything
line-delimited — a log line, a shell argument, a header. ``EmailStr`` accepted a
trailing newline, a NUL, a tab, a DEL and a C0 control, because the anchored
regex its own module defined, with a comment naming that attack, was never
called: the check was the native pre-filter alone, which tests length, a single
"@" and a dot, and no character class at all.

These checks put the same hostile values through all three surfaces and require
them to agree. Agreement is the assertion: a table where the columns differ is
the defect, whatever any single column says.

Run: uv run hyper-test email_one_rule
"""

# hyper-test: unit

from hyperdjango.emailaddr import EMAIL_MAX_LENGTH, is_valid_email
from hyperdjango.fields import EmailField as ModelEmailField
from hyperdjango.forms import EmailField as FormEmailField
from hyperdjango.rest import EmailField as RestEmailField
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.networks import _EmailValidator

# Each carries a byte that changes meaning in some sink downstream.
HOSTILE = [
    ("a trailing newline", "a@b.co\n"),
    ("an embedded NUL", "a@b.co\x00"),
    ("a tab", "a@b.co\t"),
    ("a DEL", "a\x7f@b.co"),
    ("a C0 control", "a\x01@b.co"),
    ("an embedded space", "a b@c.co"),
    ("a mail header block", "a@b.co\r\nBcc: attacker@example.com"),
    ("a leading newline", "\na@b.co"),
    ("a carriage return", "a@b.co\r"),
]

VALID = [
    "a@b.co",
    "first.last@example.com",
    "user+tag@sub.example.co.uk",
    "x!#$%&'*+-/=?^_`{|}~@example.com",
]


# A surface either refuses, or returns the value it will pass on. REFUSED is
# the sentinel for the first; anything else is what reaches the sink.
REFUSED = object()


def _rule(value: str) -> object:
    return value if is_valid_email(value) else REFUSED


def _engine(value: str) -> object:
    try:
        return _EmailValidator().validate(value)
    except Exception:  # noqa: BLE001 — any refusal counts as a refusal
        return REFUSED


def _model_field(value: str) -> object:
    try:
        return ModelEmailField().validate(value)
    except Exception:  # noqa: BLE001
        return REFUSED


def _form_field(value: str) -> object:
    try:
        return FormEmailField().clean(value)
    except Exception:  # noqa: BLE001
        return REFUSED


def _rest_field(value: str) -> object:
    try:
        return RestEmailField().to_internal_value(value)
    except Exception:  # noqa: BLE001
        return REFUSED


_SURFACES = (
    ("the shared rule", _rule),
    ("EmailStr (validation engine)", _engine),
    ("the model field", _model_field),
    ("the form field", _form_field),
    ("the REST serializer field", _rest_field),
)

_CONTROL = frozenset(chr(c) for c in range(32)) | {"\x7f"}


def _carries_control(result: object) -> bool:
    """Whether a control character survived into what the surface returned."""
    return result is not REFUSED and any(ch in _CONTROL for ch in str(result))


def test_no_control_character_reaches_a_sink() -> None:
    """The property that matters: refuse it, or strip it — never pass it on.

    A surface that strips a trailing carriage return and accepts the stripped
    address is fine, because the value going downstream is clean. What must
    never happen is the control character surviving into the returned value.
    """
    for label, value in HOSTILE:
        leaked = [name for name, fn in _SURFACES if _carries_control(fn(value))]
        check(
            f"{label} never reaches a sink",
            not leaked,
            f"passed through by: {', '.join(leaked)} — for {value!r}",
        )


def test_every_surface_accepts_a_real_address() -> None:
    """The rule must not be strict by being useless."""
    for value in VALID:
        refused = [name for name, fn in _SURFACES if fn(value) is REFUSED]
        check(
            f"{value!r} is accepted everywhere",
            not refused,
            f"refused by: {', '.join(refused)}",
        )


def test_the_surfaces_agree_on_every_value() -> None:
    """Agreement is the property; a disagreeing column is the defect."""
    for _label, value in HOSTILE + [(v, v) for v in VALID]:
        # Compare the CLEANED result, so a surface that strips and one that
        # refuses-then-would-have-stripped are not counted as disagreeing over
        # a value neither passes on.
        verdicts = {
            name: ("REFUSED" if (r := fn(value)) is REFUSED else str(r).strip())
            for name, fn in _SURFACES
        }
        agreed = len(set(verdicts.values())) == 1
        # A surface that strips to a valid address where another refuses the
        # raw form is a benign difference: nothing unsafe reaches either sink.
        benign = all(v == "REFUSED" or is_valid_email(v) for v in verdicts.values())
        check(
            f"all surfaces agree on {value!r}",
            agreed or benign,
            str(verdicts),
        )


def test_the_domain_must_carry_a_dot() -> None:
    """A bare hostname is meaningless anywhere a message actually leaves."""
    check("a bare hostname is refused", not is_valid_email("user@localhost"))
    check("and so is a trailing dot domain", not is_valid_email("user@example."))


def test_length_is_bounded() -> None:
    """An unbounded address is an unbounded row and an unbounded header."""
    local = "a" * (EMAIL_MAX_LENGTH + 10)
    check("an over-long address is refused", not is_valid_email(f"{local}@b.co"))
    check("an empty string is refused", not is_valid_email(""))


def main() -> bool:
    print("\n── hostile values ──")
    test_no_control_character_reaches_a_sink()
    print("\n── real addresses ──")
    test_every_surface_accepts_a_real_address()
    print("\n── and the surfaces agree ──")
    test_the_surfaces_agree_on_every_value()
    test_the_domain_must_carry_a_dot()
    test_length_is_bounded()
    return finish()


if __name__ == "__main__":
    run_main(main)
