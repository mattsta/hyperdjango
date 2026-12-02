"""A connect that fails names the database it could not reach, not the password.

The native driver's connect-failure error quoted the connection string it was
given, whole: ``Failed to connect to database:
postgresql://svcuser:Sup3rS3cret@db.internal:5432/prod (err=ConnectionRefused)``.
That message is raised as a Python exception, so every caller that surfaces it
surfaces the credential with it — a traceback in a log, a CI artifact, a
failure pasted into a ticket. And it fires on exactly the path an operator is
most likely to hand to somebody else: the database is unreachable and they want
help. The Python side had already worked this out (``hyperdjango.urlsafe``
redacts every URL the platform prints); the driver had not.

Two more sites in the same file quoted a DSN verbatim — the "Invalid connection
string" refusal when the URL will not parse, and the LISTEN path's equivalent —
and an unparseable string is no less likely to carry a password than a valid
one.

All three now render the DSN through one redactor in ``db.zig``, which blanks
the password between the first ``:`` of the userinfo and the last ``@`` of the
authority and leaves everything an operator acts on — scheme, user, host, port,
database, query — in place.

What this proves, against the native extension as built:

  * a refused connect names the host, the port, the database and the user, and
    does NOT contain the password, for a password that is a plain word, one
    with an ``@`` in it, and one that is also the database name;
  * a connection string that will not parse is refused the same way, and so is
    one whose credential never opened an authority at all (the missed slash);
  * the LISTEN entry point refuses an unparseable DSN the same way;
  * a DSN with no password is quoted unchanged, so redaction did not become a
    second way to lose the information the message exists to carry.

Reverting any site to ``{s}`` of the raw string fails the check for that site.

# hyper-test: unit
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango._hyperdjango_native import _db_configure, _db_listen  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: A port nothing listens on, so the connect is refused immediately rather than
#: waiting out the timeout.
CLOSED_PORT = 1

#: Short timeout: the message is the subject, the wait is not.
CONNECT_TIMEOUT_MS = 500


def _configure_error(dsn: str) -> str:
    """``_db_configure(dsn)``'s failure message, or "" if it did not fail."""
    try:
        _db_configure(dsn, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    except Exception as exc:  # noqa: BLE001 — the message IS the subject
        return str(exc)
    return ""


def _listen_error(dsn: str) -> str:
    """``_db_listen(dsn, ...)``'s failure message, or "" if it did not fail."""
    try:
        _db_listen(dsn, "ch", lambda *_args: None)
    except Exception as exc:  # noqa: BLE001 — the message IS the subject
        return str(exc)
    return ""


def check_refused_connect_withholds_the_password() -> None:
    for label, password, unique in (
        ("plain", "Sup3rS3cret", True),
        ("with an @", "p@ssw0rd", True),
        # A password that is also the database name: the message must still
        # carry the database, so the test asks only that the CREDENTIAL
        # position no longer holds it.
        ("same as the database name", "prod_db", False),
    ):
        dsn = f"postgresql://svcuser:{password}@127.0.0.1:{CLOSED_PORT}/prod_db"
        message = _configure_error(dsn)
        check(
            f"connect refused ({label})",
            message != "",
            "connect unexpectedly succeeded",
        )
        check(
            f"connect error withholds the password ({label})",
            f":{password}@" not in message and (not unique or password not in message),
            f"message leaked it: {message}",
        )
        check(
            f"connect error keeps host, port, database and user ({label})",
            "127.0.0.1" in message
            and str(CLOSED_PORT) in message
            and "prod_db" in message
            and "svcuser" in message,
            f"message lost the operator's map: {message}",
        )
        check(
            f"connect error says the value was withheld ({label})",
            "<redacted>" in message,
            f"no redaction marker: {message}",
        )


def check_unparseable_dsn_withholds_the_password() -> None:
    # A port no integer can hold: std.Uri refuses the string outright, which is
    # the refusal that used to echo it whole.
    dsn = "postgresql://svcuser:Sup3rS3cret@db.internal:99999999999999/prod_db"
    message = _configure_error(dsn)
    check("unparseable DSN refused", message != "", "configure unexpectedly succeeded")
    check(
        "unparseable DSN withholds the password",
        "Sup3rS3cret" not in message,
        f"message leaked it: {message}",
    )
    check(
        "unparseable DSN keeps the user and the database",
        "svcuser" in message and "prod_db" in message,
        f"message lost the operator's map: {message}",
    )


def check_listen_withholds_the_password() -> None:
    message = _listen_error(
        "postgresql://svcuser:Sup3rS3cret@db.internal:99999999999999/prod_db"
    )
    check(
        "LISTEN refuses an unparseable DSN",
        message != "",
        "listen unexpectedly succeeded",
    )
    check(
        "LISTEN error withholds the password",
        "Sup3rS3cret" not in message,
        f"message leaked it: {message}",
    )


def check_a_missed_slash_still_withholds_the_password() -> None:
    # `postgres:/user:pass@host/db` — one slash instead of two. The URL grammar
    # reads the credential as part of the path, so a redactor that only looks
    # inside an authority finds nothing to withhold and the refusal prints it.
    message = _configure_error("postgresql:/svcuser:Sup3rS3cret@db.internal/prod_db")
    check("missed-slash DSN refused", message != "", "configure unexpectedly succeeded")
    check(
        "missed-slash DSN withholds the password",
        "Sup3rS3cret" not in message,
        f"message leaked it: {message}",
    )


def check_passwordless_dsn_is_quoted_whole() -> None:
    dsn = f"postgresql://svcuser@127.0.0.1:{CLOSED_PORT}/prod_db"
    message = _configure_error(dsn)
    check(
        "passwordless connect refused", message != "", "connect unexpectedly succeeded"
    )
    check(
        "passwordless DSN is quoted unchanged",
        dsn in message and "<redacted>" not in message,
        f"a DSN with nothing to withhold was altered: {message}",
    )


def main() -> bool:
    print("=" * 70)
    print("Native DSN redaction: a failure names the database, not the password")
    print("=" * 70)
    check_refused_connect_withholds_the_password()
    check_unparseable_dsn_withholds_the_password()
    check_listen_withholds_the_password()
    check_a_missed_slash_still_withholds_the_password()
    check_passwordless_dsn_is_quoted_whole()
    return finish()


if __name__ == "__main__":
    run_main(main)
