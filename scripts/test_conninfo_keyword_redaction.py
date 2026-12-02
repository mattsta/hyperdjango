"""A keyword connection string is redacted, on both sides, the same way.

# hyper-test: unit

Run: uv run hyper-test conninfo_keyword_redaction
     uv run hyper-test conninfo_keyword_redaction --build=debug

What was wrong
--------------
PostgreSQL takes a connection string in two shapes. One is a URL,
``postgresql://app:Sup3rS3cret@db.internal/orders``, and both of this
platform's redactors knew it: ``hyperdjango.urlsafe.redact_url_password``
splits the userinfo with ``urlsplit`` and ``db.zig``'s ``redactDsn`` scans for
the same split so it also covers a URL that failed to parse. The other is
libpq's KEYWORD form, ``host=db.internal user=app password=Sup3rS3cret
dbname=orders``, which has no userinfo at all — and neither redactor found
anything in it, so both handed it back untouched.

Untouched is not a quiet failure here. It is the paths that PRINT a connection
string that redact one, and those paths are the failures: the native driver's
refusal of a string that is not a URL quotes the string it was handed, and a
keyword string is never a URL, so that refusal is exactly where such a
``DATABASE_URL`` ends up. The doctor's ``database/db_connect`` hint quotes it,
``hyper doctor --json`` writes it to a file, and the systemd installer masks
env values with the same function. A password in that form printed whole
everywhere a password in URL form was withheld.

The same keyword can also appear in a URL's query — libpq reads a URI's query
parameters as connection keywords, so ``postgresql://db/orders?password=x`` IS
a password — and neither side looked there either.

What this proves
----------------
One rule, stated once and implemented twice, so the two implementations are
held to the same answer rather than to the same intention:

* **Parity, byte for byte.** Every case below is run through the Python
  redactor AND through the native one (reached by handing the string to
  ``_db_configure``, whose refusal message renders it through ``redactDsn``,
  last, after the extension's ``DSN_LABEL``),
  and the two answers are compared to each other as well as to the expected
  text. A rule that drifts between the two sides is the defect this is for.
* **The secret is gone and the rest is not.** Each case asserts both: the
  password bytes do not appear, and the host, user, database and every other
  parameter do.
* **The hostile spellings libpq accepts.** No blank before the keyword at the
  start of the string; runs of blanks and tabs; blanks around the ``=``;
  single-quoted values with a blank and with an escaped quote in them; an
  unterminated quote; an empty value; a value that is itself ``password=``;
  the keyword last with nothing after it; ``sslpassword`` beside ``password``;
  upper case; and a word that merely ENDS in the keyword
  (``reset_password=1``), which is not a parameter and must survive.
* **A URL that carries ``password=`` in its query** is redacted there too, and
  the parameter after the ``&`` survives — the two value grammars differ, and
  a conninfo value that contains an ``&`` must not be half-printed while a
  query value must stop at one.

* **One shape for every native message that names a string.** Each entry
  point's refusals (not a URL, a refused parameter, a service file or password
  file it cannot use) and a failed connect name the connection string LAST,
  after the extension's ``DSN_LABEL``, redacted exactly as the Python redactor
  redacts it, with what happened said before it. The probe above reads the
  string by that one rule, so it does not care which refusal a case earned.

Reverting the fix fails this: with ``redact_conninfo_secrets`` removed from
``urlsafe.py`` every keyword case fails on the Python side, and with
``redactConninfoSecrets`` dropped from ``redactDsn`` every keyword case fails
on the native side and every parity check fails with it.

Measured peak RSS: 62 MB (one interpreter, no server, no database).
"""

from dataclasses import dataclass

from hyperdjango._hyperdjango_native import (
    DSN_LABEL,
    _db_configure,
    _db_listen,
    _dsn_parse,
)

from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.urlsafe import REDACTED, redact_url_password, redact_urls_in_text

#: A port nothing listens on: any case that DOES parse as a URI is refused by
#: the connect rather than waiting out a timeout.
CLOSED_PORT = 1

#: Short, because the message is the subject and the wait is not.
CONNECT_TIMEOUT_MS = 500


@dataclass(frozen=True, slots=True)
class Case:
    """One connection string and the exact redaction both sides must produce."""

    label: str
    dsn: str
    expected: str
    #: Bytes that must NOT survive anywhere in the answer.
    secret: str
    #: Bytes that MUST survive, because an operator acts on them.
    keeps: tuple[str, ...]


CASES: tuple[Case, ...] = (
    Case(
        label="the plain keyword form",
        dsn="host=db.internal port=5432 user=app password=Sup3rS3cret dbname=orders",
        expected=(
            f"host=db.internal port=5432 user=app password={REDACTED} dbname=orders"
        ),
        secret="Sup3rS3cret",
        keeps=("db.internal", "5432", "user=app", "dbname=orders"),
    ),
    Case(
        label="the keyword first, with nothing before it",
        dsn="password=Sup3rS3cret host=db.internal dbname=orders",
        expected=f"password={REDACTED} host=db.internal dbname=orders",
        secret="Sup3rS3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="the keyword last, with nothing after it",
        dsn="host=db.internal dbname=orders password=Sup3rS3cret",
        expected=f"host=db.internal dbname=orders password={REDACTED}",
        secret="Sup3rS3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="a quoted value with a blank in it",
        dsn="host=db.internal password='se cret ph rase' dbname=orders",
        expected=f"host=db.internal password={REDACTED} dbname=orders",
        secret="se cret ph rase",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="a quoted value with an escaped quote in it",
        dsn="host=db.internal password='a\\'b c' dbname=orders",
        expected=f"host=db.internal password={REDACTED} dbname=orders",
        secret="a\\'b c",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="an unterminated quote takes the rest with it",
        dsn="host=db.internal password='Sup3rS3cret",
        expected=f"host=db.internal password={REDACTED}",
        secret="Sup3rS3cret",
        keeps=("db.internal",),
    ),
    Case(
        label="blanks around the equals, which libpq allows",
        dsn="host=db.internal password = Sup3rS3cret dbname=orders",
        expected=f"host=db.internal password = {REDACTED} dbname=orders",
        secret="Sup3rS3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="a tab and a run of blanks as separators",
        dsn="host=db.internal\tpassword=Sup3rS3cret   dbname=orders",
        expected=f"host=db.internal\tpassword={REDACTED}   dbname=orders",
        secret="Sup3rS3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="two literal quote characters are an ordinary value",
        dsn='host=db.internal password="" dbname=orders',
        expected=f"host=db.internal password={REDACTED} dbname=orders",
        secret='""',
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="a backslash escapes the blank that would end the value",
        dsn="host=db.internal password=Sup3r\\ S3cret dbname=orders",
        expected=f"host=db.internal password={REDACTED} dbname=orders",
        secret="Sup3r\\ S3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="a value that is itself the keyword",
        dsn="host=db.internal password=password=Sup3rS3cret dbname=orders",
        expected=f"host=db.internal password={REDACTED} dbname=orders",
        secret="Sup3rS3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="sslpassword beside password",
        dsn="host=db.internal password=Sup3rS3cret sslpassword=KeyPhras3",
        expected=f"host=db.internal password={REDACTED} sslpassword={REDACTED}",
        secret="KeyPhras3",
        keeps=("db.internal",),
    ),
    Case(
        label="upper case is still the keyword",
        dsn="host=db.internal PASSWORD=Sup3rS3cret dbname=orders",
        expected=f"host=db.internal PASSWORD={REDACTED} dbname=orders",
        secret="Sup3rS3cret",
        keeps=("db.internal", "dbname=orders"),
    ),
    Case(
        label="a word that merely ends in the keyword is not one",
        dsn="host=db.internal reset_password=1 dbname=orders",
        expected="host=db.internal reset_password=1 dbname=orders",
        secret="\x00never-appears\x00",
        keeps=("db.internal", "reset_password=1", "dbname=orders"),
    ),
    Case(
        label="a user name typed as name:password keeps the name only",
        dsn="host=db.internal user=svc:Tok3nUsr dbname=orders",
        expected=f"host=db.internal user=svc:{REDACTED} dbname=orders",
        secret="Tok3nUsr",
        keeps=("db.internal", "user=svc:", "dbname=orders"),
    ),
    Case(
        label="a quoted name:password user keeps its quotes",
        dsn="host=db.internal user='svc:Tok 3n' dbname=orders",
        expected=f"host=db.internal user='svc:{REDACTED}' dbname=orders",
        secret="Tok 3n",
        keeps=("db.internal", "user='svc:", "dbname=orders"),
    ),
    Case(
        label="a keyword string with nothing to withhold is unchanged",
        dsn="host=db.internal user=app dbname=orders",
        expected="host=db.internal user=app dbname=orders",
        secret="\x00never-appears\x00",
        keeps=("db.internal", "user=app", "dbname=orders"),
    ),
)

#: URL-shaped cases. The port is deliberately unparseable so the native side
#: refuses the URL ("connection URL parameter 'port' ...") rather than opening
#: a socket.
URL_CASES: tuple[Case, ...] = (
    Case(
        label="a URL that carries the password in its query",
        dsn="postgresql://app@db.internal:notaport/orders?password=Sup3rS3cret&application_name=api",
        expected=(
            "postgresql://app@db.internal:notaport/orders"
            f"?password={REDACTED}&application_name=api"
        ),
        secret="Sup3rS3cret",
        keeps=("db.internal", "orders", "application_name=api"),
    ),
    Case(
        label="a URL carrying one in the userinfo AND one in the query",
        dsn="postgresql://app:Inl1ne@db.internal:notaport/orders?sslpassword=KeyPhras3",
        expected=(
            f"postgresql://app:{REDACTED}@db.internal:notaport/orders"
            f"?sslpassword={REDACTED}"
        ),
        secret="KeyPhras3",
        keeps=("db.internal", "orders", "app"),
    ),
    Case(
        label="a query value ends at the ampersand, not at the end",
        dsn="postgresql://db.internal:notaport/orders?password=a&application_name=api",
        expected=(
            f"postgresql://db.internal:notaport/orders?password={REDACTED}"
            "&application_name=api"
        ),
        secret="\x00never-appears\x00",
        keeps=("db.internal", "orders", "application_name=api"),
    ),
    Case(
        label="a URL whose user parameter is name:password",
        dsn="postgresql://db.internal:notaport/orders?user=svc:Tok3nQry&application_name=api",
        expected=(
            f"postgresql://db.internal:notaport/orders?user=svc:{REDACTED}"
            "&application_name=api"
        ),
        secret="Tok3nQry",
        keeps=("db.internal", "orders", "user=svc:", "application_name=api"),
    ),
    Case(
        label="a URL whose user parameter has its colon percent-encoded",
        dsn="postgresql://db.internal:notaport/orders?user=svc%3ATok3nEnc",
        expected=f"postgresql://db.internal:notaport/orders?user=svc%3A{REDACTED}",
        secret="Tok3nEnc",
        keeps=("db.internal", "orders", "user=svc%3A"),
    ),
    Case(
        label="a userinfo user name with its colon percent-encoded",
        dsn="postgresql://svc%3ATok3nUi@db.internal:notaport/orders",
        expected=f"postgresql://svc%3A{REDACTED}@db.internal:notaport/orders",
        secret="Tok3nUi",
        keeps=("db.internal", "orders", "svc%3A"),
    ),
    Case(
        label="userinfo written into the database name",
        dsn="postgresql://db.internal:notaport/svc:Tok3nDb@db2.internal/orders",
        expected=f"postgresql://db.internal:notaport/svc:{REDACTED}@db2.internal/orders",
        secret="Tok3nDb",
        keeps=("db.internal", "db2.internal", "orders", "svc:"),
    ),
    Case(
        label="userinfo in the database name behind a user the caller filled in",
        dsn="postgresql://app@db.internal:notaport/svc:Tok3nDb2@db2.internal/orders",
        expected=f"postgresql://app@db.internal:notaport/svc:{REDACTED}@db2.internal/orders",
        secret="Tok3nDb2",
        keeps=("app@db.internal", "db2.internal", "orders", "svc:"),
    ),
    Case(
        label="a URL with no password keyword is only userinfo-redacted",
        dsn="postgresql://app:Inl1ne@db.internal:notaport/orders?application_name=api",
        expected=(
            f"postgresql://app:{REDACTED}@db.internal:notaport/orders"
            "?application_name=api"
        ),
        secret="Inl1ne",
        keeps=("db.internal", "orders", "application_name=api"),
    ),
)


def native_redaction(dsn: str) -> str:
    """What ``db.zig``'s ``redactDsn`` makes of *dsn*.

    Reached through ``_db_configure``, which refuses a keyword string (not a
    URL) and a URL with a non-numeric port before anything is configured, so
    nothing in this process's pool is touched. Every native message that names
    a connection string names it LAST, after ``DSN_LABEL`` (published by the
    extension from the constant the messages are written with), so the
    redacted string is everything after the first label — whichever refusal
    the string earned.
    """
    try:
        _db_configure(dsn, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    except Exception as exc:  # noqa: BLE001 — the message IS the subject
        message = str(exc)
    else:
        return "<configure did not fail>"
    if DSN_LABEL not in message:
        return f"<no {DSN_LABEL!r} in message: {message}>"
    return message.split(DSN_LABEL, 1)[1]


def check_case(case: Case, *, native: bool) -> None:
    """Both redactors agree with each other and with the expected text."""
    got_python = redact_url_password(case.dsn)
    check(
        f"python: {case.label}",
        got_python == case.expected,
        f"got {got_python!r}, want {case.expected!r}",
    )
    check(
        f"python withholds the credential: {case.label}",
        case.secret not in got_python,
        f"{case.secret!r} survived in {got_python!r}",
    )
    for kept in case.keeps:
        check(
            f"python keeps {kept!r}: {case.label}",
            kept in got_python,
            f"missing from {got_python!r}",
        )
    if not native:
        return
    got_native = native_redaction(case.dsn)
    check(
        f"native: {case.label}",
        got_native == case.expected,
        f"got {got_native!r}, want {case.expected!r}",
    )
    check(
        f"the two sides agree: {case.label}",
        got_native == got_python,
        f"native {got_native!r} vs python {got_python!r}",
    )


def test_keyword_connection_strings() -> None:
    for case in CASES:
        check_case(case, native=True)


def test_url_connection_strings() -> None:
    for case in URL_CASES:
        check_case(case, native=True)


def test_a_sentence_quoting_a_keyword_string() -> None:
    """``redact_urls_in_text`` covers the keyword form too.

    The driver's failure messages quote the connection string they could not
    use, and the doctor runs those messages through this function.
    """
    text = (
        "could not connect using host=db.internal user=app "
        "password=Sup3rS3cret dbname=orders (err=ConnectionRefused)"
    )
    got = redact_urls_in_text(text)
    check(
        "a keyword string inside a sentence is redacted",
        "Sup3rS3cret" not in got,
        f"got {got!r}",
    )
    check(
        "the sentence around it survives",
        got.startswith("could not connect using host=db.internal user=app ")
        and got.endswith("dbname=orders (err=ConnectionRefused)"),
        f"got {got!r}",
    )
    check(
        "a URL in the same sentence is still redacted",
        REDACTED
        in redact_urls_in_text(
            "tried postgresql://app:Inl1ne@db.internal/orders first"
        ),
    )


def test_the_empty_and_degenerate_inputs() -> None:
    """The shapes a caller reaches this with by accident."""
    check("an empty string is an empty string", redact_url_password("") == "")
    check(
        "a bare keyword is not a parameter",
        redact_url_password("password") == "password",
    )
    check(
        "an empty value is still withheld, not reported as absent",
        redact_url_password("host=db password=") == f"host=db password={REDACTED}",
        redact_url_password("host=db password="),
    )
    check(
        "a value that looks like a keyword is not rescanned",
        redact_url_password("password=password") == f"password={REDACTED}",
        redact_url_password("password=password"),
    )


#: The credential every refusal-family case below carries, in the userinfo
#: AND as ``sslpassword``, so a message that renders the string without the
#: redactor shows it.
FAMILY_SECRET = "Fam1lyS3cret"

#: The redacted form of every family case's credentials.
_FAMILY_USERINFO = f"svc:{REDACTED}@"


@dataclass(frozen=True, slots=True)
class Family:
    """One native message that names a connection string."""

    label: str
    entry: str
    dsn: str
    #: Text the message must carry BEFORE the label, naming what happened.
    says: str


#: One case per native refusal or failure that names the string: each entry
#: point's not-a-URL and refused-parameter refusals, the new parser's refusals
#: of a service file and a password file it cannot use, and a connect that
#: fails. ``CLOSED_PORT`` keeps the connect case to an immediate refusal.
FAMILIES: tuple[Family, ...] = (
    Family(
        "configure: not a URL",
        "configure",
        f"host=db user=svc password={FAMILY_SECRET}",
        "the connection string is not a URL",
    ),
    Family(
        "configure: a refused parameter",
        "configure",
        f"postgresql://svc:{FAMILY_SECRET}@db.internal:5432/orders"
        f"?sslpassword={FAMILY_SECRET}&require_auth=x",
        "connection URL parameter 'require_auth'",
    ),
    Family(
        "configure: a service the service files do not have",
        "configure",
        f"postgresql://svc:{FAMILY_SECRET}@db.internal/orders"
        "?service=no_such_service_anywhere&servicefile=/nonexistent/pg_service.conf",
        "connection URL parameter 'servicefile'",
    ),
    Family(
        "configure: a password file that does not exist",
        "configure",
        f"postgresql://svc@db.internal/orders?sslpassword={FAMILY_SECRET}"
        "&passfile=/nonexistent/pgpass",
        "connection URL parameter 'passfile'",
    ),
    Family(
        "configure: a connect that fails",
        "configure",
        f"postgresql://svc:{FAMILY_SECRET}@127.0.0.1:{CLOSED_PORT}/orders"
        f"?sslpassword={FAMILY_SECRET}",
        "Failed to connect to database (err=",
    ),
    Family(
        "_dsn_parse: not a URL",
        "parse",
        f"host=db user=svc password={FAMILY_SECRET}",
        "the connection string is not a URL",
    ),
    Family(
        "_dsn_parse: a refused parameter",
        "parse",
        f"postgresql://svc:{FAMILY_SECRET}@db.internal/orders?requirepeer=postgres",
        "connection URL parameter 'requirepeer'",
    ),
    Family(
        "LISTEN: not a URL",
        "listen",
        f"host=db user=svc password={FAMILY_SECRET}",
        "LISTEN: the connection string is not a URL",
    ),
    Family(
        "LISTEN: a refused parameter",
        "listen",
        f"postgresql://svc:{FAMILY_SECRET}@db.internal/orders?sslmode=bogus",
        "LISTEN: connection URL parameter 'sslmode'",
    ),
)


def _family_message(case: Family) -> str:
    try:
        if case.entry == "configure":
            _db_configure(case.dsn, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
        elif case.entry == "parse":
            _dsn_parse(case.dsn)
        else:
            _db_listen(case.dsn, "ch", lambda *_args: None)
    except Exception as exc:  # noqa: BLE001 — the message IS the subject
        return str(exc)
    return "<did not fail>"


def test_every_native_message_names_the_string_one_way() -> None:
    """Every refusal family puts the redacted string last, after the label.

    The rule a reader relies on — the string is what follows the first
    ``DSN_LABEL`` — holds for each, the credential is withheld in each, and
    what happened is said before the string, not inside it.
    """
    for case in FAMILIES:
        message = _family_message(case)
        check(
            f"{case.label}: the credential is withheld",
            FAMILY_SECRET not in message,
            message,
        )
        check(
            f"{case.label}: the label appears exactly once",
            message.count(DSN_LABEL) == 1,
            message,
        )
        head, _, quoted = message.partition(DSN_LABEL)
        check(
            f"{case.label}: what happened is said before the string",
            case.says in head,
            message,
        )
        check(
            f"{case.label}: the string after the label is the redacted string",
            quoted == redact_url_password(case.dsn),
            f"quoted {quoted!r}, redactor {redact_url_password(case.dsn)!r}",
        )
        if "@" in case.dsn and "://" in case.dsn and ":" + FAMILY_SECRET in case.dsn:
            check(
                f"{case.label}: the userinfo password is the mask",
                _FAMILY_USERINFO in quoted,
                quoted,
            )


def main() -> bool:
    print("=" * 70)
    print(f"libpq keyword conninfo redaction — build under test: {build_mode}")
    print("=" * 70)
    test_keyword_connection_strings()
    test_url_connection_strings()
    test_a_sentence_quoting_a_keyword_string()
    test_the_empty_and_degenerate_inputs()
    test_every_native_message_names_the_string_one_way()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
