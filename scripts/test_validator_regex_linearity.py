#!/usr/bin/env python3
"""What the validator regexes COST on text a client chose the length of.

Every full-match validator in ``validation/core/networks.py`` is anchored with
``\\Z`` rather than ``$``, and a lint test holds that line. That is a
correctness rule about trailing newlines and it leaves a separate question
unanswered: what those patterns cost on a LONG input. A regex with nested
quantifiers backtracks superlinearly, and an email field is one of the most
reachable surfaces a platform has — a registration form takes whatever is typed
into it. Seconds of backtracking inside a request is a denial of service with no
allocation and no error to catch, and from outside it is indistinguishable from
a slow database.

What this proves: the email, name-and-email and URL validators answer a
1 000 000-character input inside a fixed budget, on the shapes that make a
backtracker work hardest — an unterminated angle bracket, a run of separators
before the address, a long display name, a long path, a long query. They
measure around twelve milliseconds; the budget is a quarter second, which is
sixteen times the slack and still orders of magnitude below what a backtracking
pattern needs.

A budget is used rather than a growth ratio ON PURPOSE. A ratio needs a small
baseline measurement to divide by, and a baseline of a millisecond taken on a
machine running the rest of the suite is mostly scheduler noise — the first
version of this file used one and reported a backtracking pattern that was not
there. The cost of the largest input is a single measurement, taken best-of-
three, and a superlinear pattern cannot meet it however loaded the machine is.

The budget is proven capable of failing rather than assumed to be: ``(a+)+\\Z``
against a run of 'a' followed by one 'b' is the textbook catastrophic
backtracker, and at TWENTY-FOUR characters it already costs more than this
file's budget for a megabyte. That control is measured the same way and this
file asserts that it IS over budget. Without it, a check that never fires and a
check that cannot fire look identical.

Peak RSS: **54 MB**, from the full-suite run JSON (``peak_rss_mb``) — an
interpreter, the validation package, and one 1 000 000-character string at a
time (1 MB), built and dropped per measurement. The control string is 25 bytes.

Usage:
    uv run hyper-test validator_regex_linearity
"""

# hyper-test: unit

import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.networks import (
    _EmailValidator,
    _NameEmailValidator,
    _UrlValidator,
)

#: The length every validator is measured at. A megabyte is far more than any
#: of these fields can legitimately carry, which is the point.
HOSTILE_LENGTH: int = 1_000_000

#: The largest single string this file builds, in bytes.
MAX_INPUT_BYTES: int = HOSTILE_LENGTH + 64

#: Seconds a validator may take on the hostile input. The measured cost is
#: about twelve milliseconds, so this is sixteen times the slack — enough that
#: a loaded machine cannot reach it, and far below what backtracking costs.
BUDGET_SECONDS: float = 0.25

#: Repeats per measurement, so one scheduling hiccup does not decide a result.
REPEATS: int = 3

#: The control backtracker's length. At four steps per added character, this is
#: already over the budget above — on twenty-five bytes.
CONTROL_LENGTH: int = 24


@dataclass(frozen=True, slots=True)
class Subject:
    """One validator and the hostile string shape it is measured on."""

    name: str
    build: Callable[[int], str]
    run: Callable[[str], None]


def _ignoring_refusal(fn: Callable[[str], object]) -> Callable[[str], None]:
    """A validator that REFUSES a hostile string is still a measurement.

    The cost of REACHING the refusal is exactly what is being measured.
    """

    def call(value: str) -> None:
        try:
            fn(value)
        # blind-except: every outcome a validator can produce — a value, a
        # ValidationError, a TypeError — is a completed measurement, and none
        # of them is an error for this file, which is timing the path taken.
        except Exception:
            return

    return call


def subjects() -> tuple[Subject, ...]:
    email = _EmailValidator()
    name_email = _NameEmailValidator()
    url = _UrlValidator()
    return (
        Subject(
            "email with a long local part",
            lambda n: "a" * n + "@example.com",
            _ignoring_refusal(email.validate),
        ),
        Subject(
            "name <email> with a long display name",
            lambda n: "A" * n + " <a@example.com>",
            _ignoring_refusal(name_email.validate),
        ),
        Subject(
            "name <email> never closed",
            lambda n: "A" * n + " <a@example.com",
            _ignoring_refusal(name_email.validate),
        ),
        Subject(
            "name <email> behind a run of spaces",
            lambda n: " " * n + "<a@example.com>",
            _ignoring_refusal(name_email.validate),
        ),
        Subject(
            "name <email> of nothing but angle brackets",
            lambda n: "<" * n + "a@example.com>",
            _ignoring_refusal(name_email.validate),
        ),
        Subject(
            "url with a long path",
            lambda n: "http://example.com/" + "a" * n,
            _ignoring_refusal(url.validate),
        ),
        Subject(
            "url with a long query",
            lambda n: "http://example.com/?" + "a=b&" * (n // 4),
            _ignoring_refusal(url.validate),
        ),
        Subject(
            "url that is all scheme characters",
            lambda n: "a" * n + "://example.com",
            _ignoring_refusal(url.validate),
        ),
    )


def measure(subject: Subject, length: int) -> float:
    """Seconds for one validation at ``length``, best of REPEATS."""
    value = subject.build(length)
    assert len(value) <= MAX_INPUT_BYTES, f"{subject.name} built {len(value)} bytes"
    best = float("inf")
    for _ in range(REPEATS):
        started = time.perf_counter()
        subject.run(value)
        best = min(best, time.perf_counter() - started)
    return best


def test_validators_answer_a_megabyte_within_budget() -> None:
    for subject in subjects():
        elapsed = measure(subject, HOSTILE_LENGTH)
        # timing-window: backtracking has no condition to read — Python's re
        # counts no steps and allocates nothing while it backtracks — so a cost
        # bound is the only statement there is. It is a bounded negative, far
        # from the host's speed: best of three, sixteen times the measured
        # cost, orders of magnitude under a backtracker, and proven able to
        # fail by the catastrophic control below.
        check(
            f"{subject.name}: a megabyte within {BUDGET_SECONDS}s",
            elapsed < BUDGET_SECONDS,
            f"{elapsed * 1000:.1f} ms — the pattern backtracks on this shape",
        )


def test_the_budget_can_fail() -> None:
    """A check that cannot fire and one that never fires look identical.

    ``(a+)+\\Z`` against a run of 'a' followed by one 'b' costs four times as
    much for every character added, so twenty-four characters already exceed
    the budget this file allows for a MILLION.
    """
    catastrophic = re.compile(r"(a+)+\Z")
    control = Subject(
        "control: a deliberately catastrophic pattern",
        lambda n: "a" * n + "b",
        lambda value: bool(catastrophic.match(value)),
    )
    elapsed = measure(control, CONTROL_LENGTH)
    check(
        "the control backtracker is over budget on 25 characters",
        elapsed >= BUDGET_SECONDS,
        f"{elapsed * 1000:.1f} ms — a known catastrophic pattern came in under "
        f"the {BUDGET_SECONDS}s budget, so this file could not detect one",
    )


def main() -> bool:
    test_validators_answer_a_megabyte_within_budget()
    test_the_budget_can_fail()
    return finish()


if __name__ == "__main__":
    run_main(main)
