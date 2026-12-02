"""Connection URLs built and completed from parts go through one helper and
keep everything the native parser reads.

What was wrong: the Python side completed and rebuilt connection URLs with
``urllib.parse``, which cannot read what the native driver now accepts. A host
list (``postgresql://a:5432,b:5433/db``) made ``urlparse().port`` raise; a
percent-encoded socket directory came back LOWERCASED from ``.hostname``
(``%2FVar%2FRun`` -> ``/var/run``); a URL with an empty authority
(``postgresql:///db?host=/tmp``) lost its ``//`` in ``urlunsplit``, because
``postgresql`` is not in ``urllib.parse.uses_netloc`` -- and ``postgresql:/db``
is not a connection URL; and a ``service=`` URL had a host and user filled in
that then won over the service section.

What this proves, by reading each result back through the native parser
(``connparams.describe_connection_url``):

- ``conf.fill_url_auth`` fills each missing component as libpq does --
  ``PGPASSWORD`` a URL's missing password even when it names user and host --
  completes a host-list URL, keeps a socket directory's
  case, leaves a ``?user=`` / ``?host=`` alone and a ``service`` URL untouched;
- ``conf.unsplit_url`` keeps the ``//`` of an empty authority;
- ``connparams.connection_url`` builds a socket-directory URL, a host-list URL
  and a URL from a password without a user;
- ``merge_connection_parameters`` adds what is new, skips what is the same,
  appends ``options`` settings, and refuses by name a parameter the URL says
  differently (in the authority or the query) and one the driver does not
  support -- with the native parser's own reason;
- the GSSAPI parameters (``gssencmode``, ``krbsrvname``, ``gsslib``,
  ``gssdelegation`` -- libpq's names, which asyncpg also uses) pass through and
  are read, and ``gsslib=sspi`` is refused by name;
- ``connect_parameters`` takes libpq's keywords only: another driver's
  spelling of a libpq parameter (``database``, ``ssl``, ``direct_tls``,
  ``server_settings``, ``command_timeout``) is refused naming the libpq
  parameter to write instead;
- a libpq parameter the platform owns as a setting (``connect_timeout``, the
  keepalives, ``tcp_user_timeout``) is refused naming that setting -- one that
  is registered -- and its ``HYPER_`` environment spelling.

Peak RSS: ~60 MB (no connection is opened).

Run: uv run hyper-test connparams
"""

# hyper-test: unit

from __future__ import annotations

import os
from urllib.parse import urlsplit

from hyperdjango.conf import SETTING_DEFINITIONS, fill_url_auth, unsplit_url
from hyperdjango.connparams import (
    USE_INSTEAD,
    connect_parameters,
    connection_url,
    describe_connection_url,
    merge_connection_parameters,
    split_authority,
)
from hyperdjango.testkit import check, finish, run_main


def refusal(url: str, params: dict[str, str]) -> str:
    """Why ``merge_connection_parameters(url, params)`` refused, or a marker."""
    try:
        merge_connection_parameters(url, params)
    except ValueError as exc:
        return str(exc)
    return "<accepted>"


def main() -> bool:
    auth = split_authority("u:p%40w@a:1,[::1]:2,%2FVar%2Frun")
    check(
        "split_authority reads a host list, IPv6 and a socket directory",
        (auth.user, auth.password, auth.hosts, auth.ports)
        == ("u", "p%40w", "a,::1,/Var/run", "1,2,"),
        auth,
    )

    filled = fill_url_auth("postgresql://a:5432,b:5433/db")
    target = describe_connection_url(filled)
    check(
        "a host-list URL is completed, every host kept",
        [(h.host, h.port) for h in target.hosts] == [("a", 5432), ("b", 5433)]
        and target.user != "",
        filled,
    )
    filled = fill_url_auth("postgresql://%2FVar%2FRun%2Fpg/db")
    check(
        "a socket directory keeps its case",
        describe_connection_url(filled).hosts[0].host == "/Var/Run/pg",
        filled,
    )
    filled = fill_url_auth("postgresql:///db?host=/tmp&user=ops")
    check(
        "a ?host= and ?user= are not shadowed by filled-in ones",
        filled == "postgresql:///db?host=/tmp&user=ops",
        filled,
    )
    filled = fill_url_auth("postgresql:///?service=jobs")
    check(
        "a service URL is left to its section",
        filled == "postgresql:///?service=jobs",
        filled,
    )

    # PGPASSWORD fills a missing password whatever else the URL names, as
    # libpq does: it used to be skipped once the URL named user and host.
    saved = os.environ.get("PGPASSWORD")
    # These URLs name no port: a PGPORT in the environment would be filled in.
    saved_pgport = os.environ.pop("PGPORT", None)
    os.environ["PGPASSWORD"] = "s3cr@t"
    try:
        filled = fill_url_auth("postgresql://ops@db.internal/app")
        check(
            "PGPASSWORD fills the password of a URL naming user and host",
            filled == "postgresql://ops:s3cr%40t@db.internal/app"
            and describe_connection_url(filled).user == "ops",
            filled,
        )
        filled = fill_url_auth("postgresql://ops:given@db.internal/app")
        check(
            "a password the URL carries wins over PGPASSWORD",
            filled == "postgresql://ops:given@db.internal/app",
            filled,
        )
        filled = fill_url_auth("postgresql://db.internal/app")
        check(
            "and a bare-host URL takes it too, beside the filled user",
            ":s3cr%40t@db.internal" in filled,
            filled,
        )
        del os.environ["PGPASSWORD"]
        filled = fill_url_auth("postgresql://ops@db.internal/app")
        check(
            "with no PGPASSWORD a URL naming user and host is returned as written",
            filled == "postgresql://ops@db.internal/app",
            filled,
        )
    finally:
        if saved is None:
            os.environ.pop("PGPASSWORD", None)
        else:
            os.environ["PGPASSWORD"] = saved
        if saved_pgport is not None:
            os.environ["PGPORT"] = saved_pgport

    # PGPORT fills a single host's missing port whatever else the URL names:
    # it used to reach `postgres://db/app` and not `postgres://ops@db/app`.
    saved_port = os.environ.get("PGPORT")
    saved_password = os.environ.pop("PGPASSWORD", None)
    os.environ["PGPORT"] = "6543"
    try:
        filled = fill_url_auth("postgresql://ops@db.internal/app")
        check(
            "PGPORT fills the port of a URL naming user and host",
            filled == "postgresql://ops@db.internal:6543/app",
            filled,
        )
        filled = fill_url_auth("postgresql://ops@db.internal:5432/app")
        check(
            "a port the URL carries wins over PGPORT",
            filled == "postgresql://ops@db.internal:5432/app",
            filled,
        )
        filled = fill_url_auth("postgresql://ops@a,b/app")
        check(
            "a host list is not given PGPORT on its last host",
            filled == "postgresql://ops@a,b/app",
            filled,
        )
    finally:
        if saved_port is None:
            os.environ.pop("PGPORT", None)
        else:
            os.environ["PGPORT"] = saved_port
        if saved_password is not None:
            os.environ["PGPASSWORD"] = saved_password

    kept = unsplit_url(urlsplit("postgresql:///db?host=/tmp"))
    check(
        "unsplit_url keeps the // of an empty authority",
        kept == "postgresql:///db?host=/tmp",
        kept,
    )

    built = connection_url(host="/var/run/postgresql", port=5433, dbname="d", user="u")
    target = describe_connection_url(built)
    check(
        "connection_url: a socket directory",
        target.hosts[0].unix
        and target.hosts[0].port == 5433
        and target.database == "d",
        built,
    )
    built = connection_url(
        host="a,b", port="1,2", dbname="d", user="u", password="p@ss"
    )
    target = describe_connection_url(built)
    check(
        "connection_url: a host list with a port each",
        [(h.host, h.port) for h in target.hosts] == [("a", 1), ("b", 2)]
        and target.has_password,
        built,
    )
    built = connection_url(host="h", dbname="d", password="secret")
    check(
        "connection_url: a password with no user rides as ?password=",
        describe_connection_url(built).has_password
        and "@" not in urlsplit(built).netloc,
        built,
    )

    merged = merge_connection_parameters(
        "postgresql://u@h/db?options=-cwork_mem%3D8MB",
        {"sslmode": "require", "dbname": "db", "options": "-c lock_timeout=5s"},
    )
    target = describe_connection_url(merged)
    check(
        "merge adds what is new, skips what is the same, appends options",
        target.sslmode == "require"
        and target.settings.get("work_mem") == "8MB"
        and target.settings.get("lock_timeout") == "5s"
        and merged.count("dbname") == 0,
        merged,
    )
    got = refusal("postgresql://u@h/db", {"dbname": "other"})
    check(
        "a parameter contradicting the authority is refused by name",
        "'dbname'" in got and "authority" in got,
        got,
    )
    got = refusal("postgresql://u@h/db?sslmode=disable", {"sslmode": "require"})
    check(
        "a parameter contradicting the query is refused by name",
        "'sslmode'" in got and "query string" in got,
        got,
    )
    got = refusal("postgresql://u@h/db", {"sslkeylogfile": "/x.log"})
    check(
        "an unsupported parameter is refused with the native parser's reason",
        "'sslkeylogfile'" in got and "TLS secrets" in got,
        got,
    )
    got = refusal("postgresql://u@h/db", {"sslmode": "fastest"})
    check(
        "a value the parser refuses is refused before any connect",
        "'sslmode'" in got,
        got,
    )

    for key, instead in USE_INSTEAD.items():
        try:
            connect_parameters({key: "x"})
            said = "<accepted>"
        except ValueError as exc:
            said = str(exc)
        check(
            f"{key!r} is refused naming the libpq parameter to write",
            f"'{key}'" in said and instead in said,
            said,
        )
    check(
        "libpq keywords pass through as URL values",
        connect_parameters({"dbname": "d", "port": 5433, "sslsni": True})
        == {"dbname": "d", "port": "5433", "sslsni": "1"},
    )

    # GSSAPI: libpq's names (which asyncpg also uses) pass straight through.
    gss = connect_parameters(
        {
            "gssencmode": "require",
            "krbsrvname": "pgsvc",
            "gsslib": "gssapi",
            "gssdelegation": True,
        }
    )
    target = describe_connection_url(
        merge_connection_parameters("postgresql://u@h/db", gss)
    )
    check(
        "gssencmode, krbsrvname, gsslib and gssdelegation merge and are read",
        (target.gssencmode, target.krbsrvname, target.gssdelegation)
        == ("require", "pgsvc", True),
        target,
    )
    default = describe_connection_url("postgresql://u@h/db")
    check(
        "no GSSAPI parameter reads libpq's defaults (prefer, postgres, no delegation)",
        (default.gssencmode, default.krbsrvname, default.gssdelegation)
        == ("prefer", "postgres", False),
        default,
    )
    try:
        connect_parameters({"gsslib": "sspi"})
        merge_connection_parameters("postgresql://u@h/db", {"gsslib": "sspi"})
        said = "<accepted>"
    except ValueError as exc:
        said = str(exc)
    check(
        "gsslib=sspi (Windows's library) is refused by name with the parser's reason",
        "'gsslib'" in said and "SSPI" in said,
        said,
    )

    # A libpq parameter the platform owns as a setting is refused naming THAT
    # setting -- one that exists -- and the environment variable spelling it.
    for key, setting in (
        ("connect_timeout", "CONNECT_TIMEOUT_MS"),
        ("keepalives", "DB_TCP_KEEPALIVE"),
        ("keepalives_idle", "DB_TCP_KEEPALIVE_IDLE_SECONDS"),
        ("keepalives_interval", "DB_TCP_KEEPALIVE_INTERVAL_SECONDS"),
        ("keepalives_count", "DB_TCP_KEEPALIVE_COUNT"),
        ("tcp_user_timeout", "DB_TCP_USER_TIMEOUT_MS"),
    ):
        try:
            connect_parameters({key: "5"})
            said = "<accepted>"
        except ValueError as exc:
            said = str(exc)
        check(
            f"{key} is refused naming the registered setting {setting} and "
            f"HYPER_{setting}",
            setting in SETTING_DEFINITIONS
            and f"platform's {setting} setting" in said
            and f"HYPER_{setting}" in said,
            said,
        )

    return finish()


if __name__ == "__main__":
    run_main(main)
