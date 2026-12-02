"""An account's email is held to the one address rule, by every writer.

What was wrong. The platform had one address rule (``hyperdjango.emailaddr``)
and three surfaces that used it — ``EmailStr``, the form field and the model
``EmailField`` — but the two places an ACCOUNT's address actually arrives did
not. ``rest.EmailField`` checked only for an ``@``, so a registration body
could carry ``a@b.co\\r\\nBcc: x@evil.test`` or ``a b@c`` into
``PermissionChecker.create_user``; and ``User.email`` was a bare ``str``
column with no rule at all, so ``create_user``, an admin form, a set-based
update or a raw INSERT stored whatever it was given — the address every
password-reset and notification mail is then sent to.

What the fix is. The address grammar is one pattern, ``EMAIL_PATTERN``, that
Python compiles for ``is_valid_email`` and that the account table declares as
its CHECK (``chk_hyper_users_email_address``: empty, or the pattern), so the
database holds every writer to the rule the code holds constructions to.
``User`` refuses an invalid address at construction, naming the field, and
``rest.EmailField`` delegates to the rule.

What this proves: PostgreSQL's regex engine and Python's agree on the pattern
for every hostile and valid case (the claim that makes one pattern two
engines' rule); ``rest.EmailField`` refuses what the rule refuses without
echoing it; ``User(...)`` and ``create_user`` refuse an invalid address and
accept a valid or empty one; and the CHECK refuses an invalid address written
by a set-based update and by a raw INSERT, while an empty one is stored.

# hyper-test: db_isolated
"""

import asyncio

from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, drop_rbac_tables, ensure_rbac_tables
from hyperdjango.database import Database, set_db
from hyperdjango.emailaddr import EMAIL_PATTERN, is_valid_email
from hyperdjango.rest import EmailField as RestEmailField
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core import ValidationError

DB_URL = isolated_database_url()

CASES = [
    "a@b.co",
    "first.last@example.com",
    "user+tag@sub.example.co.uk",
    "x!#$%&'*+-/=?^_`{|}~@example.com",
    "a@b.co\n",
    "a@b.co\x01",
    "a@b.co\t",
    "a\x7f@b.co",
    "a b@c.co",
    "a@b.co\r\nBcc: attacker@example.com",
    "\na@b.co",
    "a@localhost",
    "a@b..co",
    "@b.co",
    "a@",
    "a@-b.co",
    "a@b-.co",
    "no-at-sign",
]


def rest_field_cases() -> None:
    print("\n── The REST field is the rule ──")
    field = RestEmailField()
    for value in CASES:
        try:
            accepted = field.to_internal_value(value) == value
            message = ""
        except ValueError as exc:
            accepted = False
            message = str(exc)
        check(
            f"rest.EmailField agrees with the rule on {value!r}",
            accepted == is_valid_email(value),
        )
        if message:
            check(
                f"…and does not echo the refused value {value!r}",
                value not in message,
                message,
            )


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        print("\n── One pattern, two engines ──")
        for value in CASES:
            matched = await db.query_val("SELECT $1::text ~ $2", value, EMAIL_PATTERN)
            check(
                f"PostgreSQL reads the pattern as Python does for {value!r}",
                bool(matched) == is_valid_email(value),
                f"postgres={matched} python={is_valid_email(value)}",
            )

        await drop_rbac_tables(db)
        await ensure_rbac_tables(db)

        print("\n── The account refuses an invalid address ──")
        try:
            User(username="bad", email="a@b.co\r\nBcc: x@evil.test")
            check("User(...) refuses a header block as its email", False)
        except ValidationError as exc:
            check(
                "User(...) refuses a header block, naming the field",
                exc.field == "email",
                str(exc),
            )
        check(
            "an empty email is an account without one", User(username="e").email == ""
        )
        checker = PermissionChecker(db)
        try:
            await checker.create_user(
                "carol", "correct horse battery 42", email="a b@c"
            )
            check("create_user refuses an invalid address", False)
        except ValidationError as exc:
            check("create_user refuses an invalid address", exc.field == "email")
        check(
            "…and wrote no account",
            not await User.objects.using(db).filter(username="carol").exists(),
        )
        made = await checker.create_user(
            "dave", "correct horse battery 42", email="dave@example.com"
        )
        check("a valid address is stored", made.email == "dave@example.com")

        print("\n── The table holds every writer to it ──")
        try:
            await User.objects.using(db).filter(id=made.id).update(email="a@localhost")
            check("a set-based update cannot store an invalid address", False)
        except Exception as exc:  # noqa: BLE001 — the driver's constraint error
            check(
                "a set-based update cannot store an invalid address",
                "chk_hyper_users_email_address" in str(exc),
                str(exc),
            )
        try:
            await db.execute(
                "INSERT INTO hyper_users (username, email, password_hash) "
                "VALUES ($1, $2, '')",
                "raw",
                "a@b.co\n",
            )
            check("a raw INSERT cannot store an invalid address", False)
        except Exception as exc:  # noqa: BLE001 — the driver's constraint error
            check(
                "a raw INSERT cannot store an invalid address",
                "chk_hyper_users_email_address" in str(exc),
                str(exc),
            )
        await User.objects.using(db).filter(id=made.id).update(email="")
        stored = await User.objects.using(db).filter(id=made.id).first()
        check("an empty address is stored", stored.email == "")
    finally:
        await drop_rbac_tables(db)
        await db.disconnect()


def main() -> bool:
    rest_field_cases()
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
