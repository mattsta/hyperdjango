"""Connection parameters merged into a database URL — the ONE way a caller
that holds separate connection settings (a ``[db_params]`` table, keyword
arguments) turns them into the URL the native
driver reads.

The URL stays the one authority on what a connection is: everything here
produces a URL, and :func:`merge_connection_parameters` refuses, by name, a
parameter the native URL parser does not honour (``zig/src/dsn.zig``; the set
is :data:`SUPPORTED_PARAMETERS`, read from the parser itself) and a parameter
that says something different from what the URL already says. The merged URL
is then read by the native parser (``_dsn_parse``), so a value it refuses —
``sslmode=fastest``, a password file with group access — is refused here,
before any connection is attempted, in the parser's own words.

libpq's keywords are the one spelling (``sslmode``, ``sslrootcert``,
``target_session_attrs``, ``passfile``, ``service``, ``dbname`` …): the URL's
own vocabulary, and the one the native parser reads. A key that is not one is
refused by name, and a key another driver spells for a libpq parameter
(:data:`USE_INSTEAD`: ``database``, ``ssl``, ``direct_tls``,
``server_settings``, ``command_timeout``) is refused naming the parameter to
write instead. asyncpg's GSSAPI keywords (``krbsrvname``, ``gsslib``) ARE
libpq's, so they pass straight through.
"""

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final
from urllib.parse import SplitResult, parse_qsl, quote, unquote, urlencode, urlsplit

from hyperdjango._hyperdjango_native import DSN_LABEL, _dsn_parameters, _dsn_parse
from hyperdjango.conf import unsplit_url
from hyperdjango.native._crypto import token_hex

#: Every connection parameter the native URL parser honours — read from the
#: parser (``dsn.SUPPORTED_PARAMETERS``), so the two cannot drift.
SUPPORTED_PARAMETERS: Final[frozenset[str]] = frozenset(_dsn_parameters())

#: The parameters the URL's authority (``user:password@host:port/dbname``)
#: can also carry.
ADDRESS_PARAMETERS: Final[frozenset[str]] = frozenset(
    {"host", "port", "user", "password", "dbname"}
)

#: Keys other drivers spell for a libpq connection parameter, each with the
#: parameter to write instead. Refused, never translated: one spelling per
#: parameter.
USE_INSTEAD: Final[frozendict[str, str]] = frozendict(
    {
        "database": "dbname",
        "ssl": "sslmode (and sslrootcert for the trust store, e.g. "
        'sslrootcert = "system")',
        "direct_tls": 'sslnegotiation = "direct"',
        "server_settings": 'options = "-c name=value ..."',
        "command_timeout": ('options = "-c statement_timeout=<milliseconds>"'),
    }
)

#: One value of a connection-parameter mapping.
type ConnectParamValue = str | int | float | bool


class ConnectionParameterError(ValueError):
    """A connection parameter that cannot be merged into the URL, named."""

    def __init__(self, key: str, why: str) -> None:
        self.key = key
        super().__init__(f"connection parameter {key!r} {why}")


@dataclass(frozen=True, slots=True)
class Authority:
    """What a URL's authority says: each part as written (still
    percent-encoded), ``None`` where it says nothing."""

    user: str | None
    password: str | None
    hosts: str | None
    ports: str | None


def split_authority(netloc: str) -> Authority:
    """``user:password@host:port,host:port`` read the way the native parser
    reads it (several hosts, bracketed IPv6, a percent-encoded socket
    directory) — never through ``urlsplit().port``, which refuses a host
    list, or ``.hostname``, which lowercases a socket path."""
    user: str | None = None
    password: str | None = None
    hostlist = netloc
    if "@" in netloc:
        userinfo, hostlist = netloc.rsplit("@", 1)
        name, sep, secret = userinfo.partition(":")
        user = name or None
        password = secret if sep else None
    if not hostlist:
        return Authority(user=user, password=password, hosts=None, ports=None)
    hosts: list[str] = []
    ports: list[str] = []
    for entry in hostlist.split(","):
        if entry.startswith("["):
            close = entry.find("]")
            host, port = entry[1:close], entry[close + 2 :] if close >= 0 else ""
        elif ":" in entry:
            host, _, port = entry.rpartition(":")
        else:
            host, port = entry, ""
        hosts.append(unquote(host))
        ports.append(port)
    return Authority(
        user=user,
        password=password,
        hosts=",".join(hosts) if any(hosts) else None,
        ports=",".join(ports) if any(ports) else None,
    )


def _unsupported(key: str) -> ConnectionParameterError:
    """A key the native parser does not honour, refused with the native
    parser's own reason when it has one (``sslkeylogfile``: "writing TLS
    secrets to a file is refused"), else the supported set."""
    try:
        _dsn_parse(f"postgresql://u:p@h/d?{urlencode({key: 'x'}, quote_via=quote)}")
    except ValueError as exc:
        text = str(exc)
        marker = f"'{key}' "
        if marker in text:
            reason = text.split(marker, 1)[1].split(DSN_LABEL, 1)[0]
            if not reason.startswith(
                "is not a connection parameter this driver supports"
            ):
                return ConnectionParameterError(key, reason)
    return ConnectionParameterError(
        key,
        "is not a connection parameter the native driver supports "
        f"(supported: {', '.join(sorted(SUPPORTED_PARAMETERS))})",
    )


def _scalar_text(key: str, value: ConnectParamValue) -> str:
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (str, int)):
        return str(value)
    if isinstance(value, float) and math.isfinite(value):
        return repr(value)
    raise ConnectionParameterError(
        key,
        f"is {value!r}, which has no URL form (a string, an integer or a finite number)",
    )


def connect_parameters(mapping: Mapping[str, ConnectParamValue]) -> dict[str, str]:
    """The connection parameters ``mapping`` names, as URL values.

    Keys are libpq's keywords (:data:`SUPPORTED_PARAMETERS`); a key that is
    not one is a :class:`ConnectionParameterError` naming it -- and, for a
    key in :data:`USE_INSTEAD`, the libpq parameter to write instead.
    """
    out: dict[str, str] = {}
    for key, value in mapping.items():
        if key in USE_INSTEAD:
            raise ConnectionParameterError(
                key,
                f"is not a libpq connection parameter: write {USE_INSTEAD[key]}",
            )
        if key not in SUPPORTED_PARAMETERS:
            raise _unsupported(key)
        out[key] = _scalar_text(key, value)
    return out


def merge_connection_parameters(url: str, params: Mapping[str, str]) -> str:
    """``url`` with ``params`` (connection-parameter name -> URL value) added
    to its query string, then read by the native parser.

    A name the parser does not honour is refused by name, and so is one the
    URL already sets to something else — in its query string, or (``host``,
    ``port``, ``user``, ``password``, ``dbname``) in its authority. A
    parameter the URL already sets to the same value is not repeated.
    ``options`` adds its settings to any the URL carries.
    """
    if not params:
        return url
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    present = dict(query)
    authority = split_authority(parts.netloc)
    from_authority: dict[str, str | None] = {
        "host": authority.hosts,
        "port": authority.ports,
        "user": unquote(authority.user) if authority.user is not None else None,
        "password": unquote(authority.password)
        if authority.password is not None
        else None,
        "dbname": unquote(parts.path[1:]) if len(parts.path) > 1 else None,
    }
    added: list[tuple[str, str]] = []
    for key, value in params.items():
        if key not in SUPPORTED_PARAMETERS:
            raise _unsupported(key)
        if key == "options" and "options" in present:
            query = [(k, f"{v} {value}" if k == "options" else v) for k, v in query]
            continue
        said = from_authority.get(key) if key in ADDRESS_PARAMETERS else None
        if said is None:
            said = present.get(key)
        if said is not None:
            if said != value:
                where = (
                    "authority"
                    if key in ADDRESS_PARAMETERS and from_authority.get(key) is not None
                    else "query string"
                )
                shown = (
                    "(a password)"
                    if key in {"password", "sslpassword"}
                    else repr(value)
                )
                kept = (
                    "(a password)" if key in {"password", "sslpassword"} else repr(said)
                )
                raise ConnectionParameterError(
                    key,
                    f"is {shown}, and the URL's {where} already says {kept}: "
                    "give it in one place",
                )
            continue
        added.append((key, value))
    merged = unsplit_url(
        parts._replace(query=urlencode([*query, *added], quote_via=quote))
    )
    # The native parser has the last word: a value it refuses is refused now,
    # in its own words, not when a pool first connects.
    _dsn_parse(merged)
    return merged


@dataclass(frozen=True, slots=True)
class ConnectionHost:
    """One host a target names, as the native parser read it."""

    #: The host NAME (what TLS verifies, the password file's key); empty
    #: when the target gave only a ``hostaddr``.
    host: str
    port: int
    #: ``hostaddr``: the numeric address connected to, never looked up.
    hostaddr: str | None
    unix: bool
    #: The password file supplied this host's password.
    has_passfile_password: bool


@dataclass(frozen=True, slots=True)
class ConnectionTarget:
    """What the native driver reads a connection URL to mean
    (:func:`describe_connection_url`): the hosts it will try, the TLS mode and
    files, the GSSAPI mode, service name and delegation, host selection, the
    service section and password file read, and the startup settings.
    Passwords are never carried, only whether there is one."""

    hosts: tuple[ConnectionHost, ...]
    user: str
    database: str
    has_password: bool
    sslmode: str
    sslnegotiation: str
    sslrootcert: str | None
    sslcert: str | None
    sslkey: str | None
    sslcrl: str | None
    sslcrldir: str | None
    sslsni: bool
    channel_binding: str
    gssencmode: str
    krbsrvname: str
    gssdelegation: bool
    target_session_attrs: str
    load_balance_hosts: str
    service: str | None
    passfile: str | None
    settings: frozendict[str, str]


def describe_connection_url(url: str) -> ConnectionTarget:
    """``url`` as the native parser reads it, without connecting: what a
    pool built from it would try. A parameter the parser refuses raises
    ``ValueError`` naming it, exactly as ``Database(url).connect()`` would.
    The service and password files are read as a connect reads them."""
    raw = _dsn_parse(url)
    return ConnectionTarget(
        hosts=tuple(ConnectionHost(**host) for host in raw["hosts"]),
        user=raw["user"],
        database=raw["database"],
        has_password=raw["has_password"],
        sslmode=raw["sslmode"],
        sslnegotiation=raw["sslnegotiation"],
        sslrootcert=raw["sslrootcert"],
        sslcert=raw["sslcert"],
        sslkey=raw["sslkey"],
        sslcrl=raw["sslcrl"],
        sslcrldir=raw["sslcrldir"],
        sslsni=raw["sslsni"],
        channel_binding=raw["channel_binding"],
        gssencmode=raw["gssencmode"],
        krbsrvname=raw["krbsrvname"],
        gssdelegation=raw["gssdelegation"],
        target_session_attrs=raw["target_session_attrs"],
        load_balance_hosts=raw["load_balance_hosts"],
        service=raw["service"],
        passfile=raw["passfile"],
        settings=frozendict(raw["settings"]),
    )


@dataclass(frozen=True, slots=True)
class DatabaseIdentity:
    """Which database a connection URL reaches, and nothing about the session:
    the hosts tried (name, port, numeric address, socket), the role and the
    database. Two URLs that differ only in how their sessions are labelled
    (``application_name``, ``fallback_application_name``), in TLS or GSSAPI
    settings, or in host selection reach the same rows."""

    hosts: tuple[tuple[str, int, str | None, bool], ...]
    user: str
    database: str


#: Identities already read, by URL: a URL names the same database for the
#: life of the process, and reading one consults the service and password
#: files.
_IDENTITIES: dict[str, DatabaseIdentity] = {}


def database_identity(url: str) -> DatabaseIdentity:
    """:class:`DatabaseIdentity` of ``url``, as the native parser reads it."""
    known = _IDENTITIES.get(url)
    if known is not None:
        return known
    target = describe_connection_url(url)
    identity = DatabaseIdentity(
        hosts=tuple(
            (host.host, host.port, host.hostaddr, host.unix) for host in target.hosts
        ),
        user=target.user,
        database=target.database,
    )
    _IDENTITIES[url] = identity
    return identity


def connection_url(
    *,
    host: str | None = None,
    port: int | str | None = None,
    dbname: str | None = None,
    user: str | None = None,
    password: str | None = None,
    params: Mapping[str, str] | None = None,
) -> str:
    """A connection URL from its parts: ``host`` may be a Unix-socket
    directory (``/var/run/postgresql``) or a comma-separated host list (with
    ``port`` one port or one per host), ``params`` further connection
    parameters (:func:`merge_connection_parameters` checks them)."""
    userinfo = ""
    query: dict[str, str] = {}
    if user is not None:
        userinfo = quote(user, safe="")
        if password is not None:
            userinfo += ":" + quote(password, safe="")
        userinfo += "@"
    elif password is not None:
        # No user to put it beside in the authority; libpq's keyword.
        query["password"] = password
    authority_host = ""
    port_text = None if port is None else str(port)
    if host is not None and (
        "," in host or (port_text is not None and "," in port_text)
    ):
        query["host"] = host
        if port_text is not None:
            query["port"] = port_text
    elif host is not None:
        authority_host = (
            quote(host, safe="")
            if host.startswith("/")
            else (f"[{host}]" if ":" in host else host)
        )
        if port_text is not None:
            authority_host += f":{port_text}"
    elif port_text is not None:
        query["port"] = port_text
    path = "/" + quote(dbname, safe="") if dbname else "/"
    url = unsplit_url(
        SplitResult("postgresql", f"{userinfo}{authority_host}", path, "", "")
    )
    merged = {**query, **(params or {})}
    return merge_connection_parameters(url, merged) if merged else url


#: Parameters :func:`own_session_url` replaces: what a session says it is.
_SESSION_NAME_PARAMETERS: Final = frozenset(
    {"application_name", "fallback_application_name"}
)


def own_session_url(url: str, application_name: str) -> str:
    """``url`` naming a session of its own: the same server, database and
    schema, with ``application_name`` set to ``<application_name>-<random>``
    (any application name the URL gave is replaced).

    The driver shares one pool between Database objects whose locators are
    equal, and a session-held thing -- an advisory lock, which is re-entrant
    within a session and outlives the pool's reset of a returned session --
    must not land on a session another Database of this process also uses: a
    lock that should wait would be granted at once, and one this holder ends
    would stay with the other user's session. The random suffix makes the
    locator, and so the pool, the caller's alone, and the name shows in
    ``pg_stat_activity`` what the session is for.
    """
    parts = urlsplit(url)
    pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key not in _SESSION_NAME_PARAMETERS
    ]
    pairs.append(("application_name", f"{application_name}-{token_hex(6)}"))
    # quote, not quote_plus: the driver reads a locator as libpq does, where
    # `+` is a plus sign, so a space in `options` must be written %20.
    return unsplit_url(parts._replace(query=urlencode(pairs, quote_via=quote)))


__all__ = [
    "ADDRESS_PARAMETERS",
    "ConnectionHost",
    "ConnectionTarget",
    "describe_connection_url",
    "SUPPORTED_PARAMETERS",
    "USE_INSTEAD",
    "Authority",
    "ConnectParamValue",
    "ConnectionParameterError",
    "connect_parameters",
    "connection_url",
    "merge_connection_parameters",
    "own_session_url",
    "split_authority",
]
