#!/usr/bin/env python3
# hyper-test: db_isolated
"""A connection the server refuses says what the server said, with its code.

What was wrong, twice over: when PostgreSQL answered the startup with an
ErrorResponse (an unknown database, a failed authentication), the driver
first reported only ``err=PG`` -- the server's message printed to stderr and
the connection holding it torn down -- and then carried the server's words
in the message but raised the client code 08001, so a caller branching on
``sqlstate`` could not tell "no such database" from "nothing answered".

The contract, against the real server:

* a refusal raises ``OperationalError`` (the connect failed) whose
  ``sqlstate`` is the SERVER's code -- ``3D000`` for a database that does not
  exist -- and whose message carries the server's own words and that code,
  with the password kept out of it;
* a connect no server answered (nothing listens on the port) is still an
  ``OperationalError`` with the client code ``08001``.

Peak RSS: 60 MB measured (no pool is ever opened).
"""

import asyncio
import secrets
from urllib.parse import urlsplit, urlunsplit

from hyperdjango.database import Database
from hyperdjango.db import OperationalError
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.pgwire import closed_loopback_port

DB_URL = isolated_database_url()


def url_for_database(name: str) -> str:
    """The test URL pointed at database ``name``, everything else kept."""
    return urlunsplit(urlsplit(DB_URL)._replace(path=f"/{name}"))


def url_for_dead_port() -> str:
    """The test URL pointed at a loopback port nothing listens on."""
    port = closed_loopback_port()
    parts = urlsplit(DB_URL)
    userinfo = parts.netloc.rpartition("@")[0]
    netloc = f"{userinfo}@127.0.0.1:{port}" if userinfo else f"127.0.0.1:{port}"
    return urlunsplit(parts._replace(netloc=netloc))


async def connect_error(url: str) -> OperationalError | None:
    db = Database(url, max_size=2)
    try:
        await db.connect()
    except OperationalError as error:
        return error
    finally:
        await db.disconnect()
    return None


async def run() -> None:
    missing = f"hd_no_such_db_{secrets.token_hex(4)}"
    raised = await connect_error(url_for_database(missing))
    check(
        "connecting to a database that does not exist raises OperationalError",
        raised is not None,
    )
    if raised is not None:
        message = str(raised)
        check(
            "the message carries the server's own words",
            f'database "{missing}" does not exist' in message,
            message,
        )
        check("the message names the server's SQLSTATE", "3D000" in message, message)
        check(
            "the error's code is the server's (3D000), not 08001",
            raised.sqlstate == "3D000",
            repr(raised.sqlstate),
        )
        # Where the password stands in the locator, not anywhere in the text: a
        # password equal to the user name (CI's postgres:postgres) appears in
        # the message as the user, and that is not a leak.
        password = urlsplit(DB_URL).password
        check(
            "no password in the message: the locator carries <redacted> for it",
            not password
            or (f":{password}@" not in message and ":<redacted>@" in message),
            message,
        )

    unanswered = await connect_error(url_for_dead_port())
    check(
        "a connect no server answered is an OperationalError with 08001",
        unanswered is not None and unanswered.sqlstate == "08001",
        repr(unanswered and unanswered.sqlstate),
    )


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
