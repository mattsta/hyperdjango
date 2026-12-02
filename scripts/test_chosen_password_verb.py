"""A chosen password becomes a hash only through the verb that runs the password policy.

What was wrong. ``User.set_password`` and ``PermissionChecker.create_user``
ran the password validators, but seven registration and password-change
handlers across six bundled services (rest_api, notes_api, websocket_chat,
semantic_search, forms_demo, and hypernews's registration and account
password change) kept their own user tables and hashed the submitted password
with ``hash_password`` directly. "password123", or a password that is the
username, became a real account's password on each of those paths. The
framework's own reset confirmation and admin password form each ran the
validators by hand, as a second and third copy of the same two steps.

What the fix is. ``hash_chosen_password(password, subject)`` is the one verb:
it validates against the configured chain — judged against ``subject``'s
names — and only then hashes. ``User.set_password``, the reset confirmation,
the admin password form and every service handler that hashes a chosen
password call it; a service whose account is not a
``hyperdjango.auth.user.User`` names the account with ``PasswordSubject``, and a
service on platform accounts reaches it through ``create_user`` and
``change_password``. ``tests/test_password_paths_validate.py`` refuses any
other ``hash_password`` call on a value that is not a seed credential or a
literal. Each service's e2e suite proves its handler answers a weak password
with its normal refusal (a 400) and creates nothing.

What this proves, by outcome: a common, a short and an all-numeric password
are refused with every problem named; a password that contains the subject's
username or email is refused while the same password for a different account
is accepted; an accepted password's hash verifies against it and not against
another; with no subject the verb judges length and commonness
only; ``User.set_password`` refuses through the same verb and leaves the
stored hash as it was; and a refusal answers as a 400 whose ``errors``
carries the messages under ``password``.

# hyper-test: unit
"""

from hyperdjango.auth import (
    PasswordSubject,
    PasswordValidationError,
    hash_chosen_password,
    verify_password,
)
from hyperdjango.auth.user import User
from hyperdjango.exceptions import exception_to_response
from hyperdjango.native import fast_json_loads as json_loads
from hyperdjango.testkit import check, finish, run_main

STRONG = "violet-harbour-lantern-47"


def refusal(password: str, subject: PasswordSubject | None) -> list[str]:
    """The messages the verb refuses ``password`` with, or [] when it hashes."""
    try:
        hash_chosen_password(password, subject)
    except PasswordValidationError as exc:
        return list(exc.messages)
    return []


def main() -> int:
    anonymous = PasswordSubject()
    alice = PasswordSubject(username="alice", email="alice@example.com")

    common = refusal("password123", anonymous)
    check("a common password is refused", any("common" in m for m in common), common)
    short = refusal("x7#", anonymous)
    check("a short password is refused", any("at least" in m for m in short), short)
    numeric = refusal("4815162342", anonymous)
    check(
        "an all-numeric password is refused",
        any("numeric" in m.lower() for m in numeric),
        numeric,
    )
    both = refusal("123456", anonymous)
    check("every problem is named, not just the first", len(both) >= 2, both)

    similar = "alice-riverbank-99"
    check(
        "a password containing the username is refused",
        any("similar" in m for m in refusal(similar, alice)),
    )
    check(
        "the same password for another account is accepted",
        refusal(similar, PasswordSubject(username="zed")) == [],
    )
    check(
        "a password containing the email is refused",
        refusal("alice@example.com", alice) != [],
    )

    hashed = hash_chosen_password(STRONG, alice)
    check("an accepted password's hash verifies", verify_password(STRONG, hashed))
    check(
        "and does not verify another password",
        not verify_password(STRONG + "x", hashed),
    )
    check(
        "no subject judges length and commonness only",
        refusal("alice-riverbank-99", None) == [],
    )

    user = User(username="bob", email="bob@example.com")
    user.set_password(STRONG)
    before = user.password_hash
    refused_by_user: list[str] = []
    try:
        user.set_password("bob-the-builder")
    except PasswordValidationError as exc:
        refused_by_user = list(exc.messages)
    check(
        "User.set_password refuses through the verb",
        any("similar" in m for m in refused_by_user),
        refused_by_user,
    )
    check("a refused set_password leaves the hash", user.password_hash == before)

    response = exception_to_response(
        PasswordValidationError(["This password is too common"])
    )
    body = json_loads(response.body)
    check("a refusal answers as a 400", response.status == 400, response.status)
    check(
        "whose errors carry the messages under password",
        body.get("errors") == {"password": ["This password is too common"]},
        body,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
