"""
pg.zig database backend for Django.

A complete PostgreSQL backend built on Django's base backend classes
(``django.db.backends.base``) and the native Zig PostgreSQL driver (pg.zig).
Its DB-API module is ``hyperdjango.db.dbapi``; its features, operations,
introspection, schema editor, creation and client are this package's own.

Usage:
    DATABASES = {
        'default': {
            'ENGINE': 'hyperdjango.db',
            'NAME': 'mydb',
            'USER': 'myuser',
            'PASSWORD': 'mypass',
            'HOST': 'localhost',
            'PORT': '5432',
        }
    }

All Django ORM features work — migrations, admin, querysets, raw SQL,
transactions, server-side cursors for ``.iterator()``, connection pooling
(the native pool, sized by ``POOL_SIZE``).
"""

import asyncio
import json as _stdlib_json
import threading
from collections.abc import Iterator
from contextlib import contextmanager

from django.core.exceptions import ImproperlyConfigured
from django.db import DatabaseError as WrappedDatabaseError
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import CursorDebugWrapper as BaseCursorDebugWrapper
from django.db.models.fields.json import JSONField

from hyperdjango._hyperdjango_native import _db_register_extension_types
from hyperdjango.db import dbapi
from hyperdjango.db.client import DatabaseClient
from hyperdjango.db.creation import DatabaseCreation
from hyperdjango.db.features import DatabaseFeatures
from hyperdjango.db.introspection import DatabaseIntrospection
from hyperdjango.db.operations import DatabaseOperations
from hyperdjango.db.pgzig_connection import (
    PgZigConnection,
    PgZigCursor,
    PgZigServerCursor,
    _fast_json_serialize,
)
from hyperdjango.db.schema import DatabaseSchemaEditor
from hyperdjango.logging import logger
from hyperdjango.sqlident import IdentifierError, validate_identifier


def _patched_json_from_db_value(self, value, expression, connection):
    """A JSONField value as read: the document the native driver decoded.

    The native driver decodes every json/jsonb value it receives, so what
    arrives here is already the document — a dict, a list, a number, a bool,
    None or a str. Django's own ``from_db_value`` parses its input as JSON
    text, and the one this replaces parsed any str it was given: a JSON string
    whose text is itself JSON ("123", "[1, 2]", "true") came back as an int, a
    list or a bool, and any other JSON string ("hello") raised. The document
    is returned as it is. A field with its own decoder class is handed the
    document's JSON text, since a ``JSONDecoder`` subclass decodes text.
    """
    if value is None or self.decoder is None:
        return value
    return _stdlib_json.loads(_fast_json_serialize(value), cls=self.decoder)


JSONField.from_db_value = _patched_json_from_db_value


# OPTIONS keys this backend reads itself. Every other key is a connection
# parameter and goes on the connection URL.
BACKEND_OPTIONS: frozenset[str] = frozenset(
    {"isolation_level", "assume_role", "server_side_binding", "cursor_factory", "pool"}
)


def _options_word(text: str) -> str:
    """``text`` as one word of PostgreSQL's ``options``: whitespace and
    backslashes escaped with a backslash, the way the server splits it."""
    return "".join(f"\\{ch}" if ch.isspace() or ch == "\\" else ch for ch in text)


def _append_setting(parameters: dict[str, str], setting: str) -> None:
    """Add one ``-c name=value`` to the ``options`` URL parameter."""
    present = parameters.get("options", "")
    parameters["options"] = f"{present} {setting}" if present else setting


def assumed_role(options: dict[str, str | int]) -> str | None:
    """OPTIONS ``assume_role``, validated as a role name, or None when unset.

    The role becomes a ``-c role=<name>`` startup parameter, so it is part of
    every connection the native pool opens. It is text sent to the server, not
    SQL, but a name that is not a bare identifier has no business in a
    DATABASES entry and is refused naming the key rather than forwarded.
    """
    role = options.get("assume_role")
    if not role:
        return None
    if not isinstance(role, str):
        raise ImproperlyConfigured(
            f"DATABASES OPTIONS['assume_role'] must be a role name, got {role!r}"
        )
    try:
        return validate_identifier(role, kind="role", source="OPTIONS['assume_role']")
    except IdentifierError as exc:
        raise ImproperlyConfigured(f"DATABASES {exc}") from exc


def connection_url_parameters(options: dict[str, str | int]) -> dict[str, str]:
    """The ``OPTIONS`` entries that are connection parameters, as URL values.

    The native driver reads its connection parameters off the URL's query
    string and honours each one libpq's way (every ``sslmode`` and the
    ``ssl*`` files, ``options``, ``application_name``, ``search_path``,
    ``target_session_attrs``, ``load_balance_hosts``, ``service``,
    ``passfile``, the GSSAPI ``gssencmode`` / ``krbsrvname`` / ``gsslib`` /
    ``gssdelegation``, the address keywords) or refuses it by name
    (``connect_timeout``, ``requirepeer``, ``gsslib=sspi``, anything unknown;
    ``hyperdjango.connparams.SUPPORTED_PARAMETERS`` is the set). This backend used to
    read four keys out of ``OPTIONS`` and drop the rest, so a DATABASES entry
    asking for ``sslmode=require`` connected in clear text and one naming a
    schema in ``options`` resolved every name in ``public``. Every key that is
    not the backend's own is now handed to that one parser. A value that is
    not a string or an integer (a dict, a bool) has no URL form and is refused
    here, by name.
    """
    parameters: dict[str, str] = {}
    for key, value in options.items():
        if key in BACKEND_OPTIONS:
            continue
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ImproperlyConfigured(
                f"DATABASES OPTIONS[{key!r}] is not a connection parameter this "
                f"backend reads: its value {value!r} is not a string or an integer"
            )
        parameters[key] = str(value)
    return parameters


def _get_varchar_column(data: dict[str, int | None]) -> str:
    if data["max_length"] is None:
        return "varchar"
    return "varchar({max_length})".format(**data)


def _get_decimal_column(data: dict[str, int | None]) -> str:
    if data["max_digits"] is None and data["decimal_places"] is None:
        return "numeric"
    return "numeric({max_digits}, {decimal_places})".format(**data)


def _refuse_unapplied_options(options: dict[str, str | int]) -> None:
    """Refuse, by name, the OPTIONS keys this backend has no way to honour.

    Every parameter is bound client-side by the literal writer
    (``pgzig_connection._pg_quote_literal``) and every cursor is this driver's
    own, so a DATABASES entry asking for server-side binding or naming a
    cursor class asks for something no connection will do. Accepting it would
    leave the operator believing a setting applies that never does.
    """
    if options.get("server_side_binding") is True:
        raise ImproperlyConfigured(
            "DATABASES OPTIONS['server_side_binding'] cannot be honoured: this "
            "backend binds every parameter client-side"
        )
    if options.get("cursor_factory") is not None:
        raise ImproperlyConfigured(
            "DATABASES OPTIONS['cursor_factory'] cannot be honoured: this "
            "backend's cursors are the native driver's own"
        )


class DatabaseWrapper(BaseDatabaseWrapper):
    """Django database backend using the pg.zig native PostgreSQL driver.

    Built on ``BaseDatabaseWrapper``: the column types, operators and pattern
    lookups below are PostgreSQL's, the component classes are this package's,
    and the connection is a ``PgZigConnection`` over a native pool.
    """

    vendor = "postgresql"
    display_name = "PostgreSQL"
    # Field class name -> PostgreSQL column type. A string is interpolated
    # against the field's __dict__; a callable is given it.
    data_types = {
        "AutoField": "integer",
        "BigAutoField": "bigint",
        "BinaryField": "bytea",
        "BooleanField": "boolean",
        "CharField": _get_varchar_column,
        "DateField": "date",
        "DateTimeField": "timestamp with time zone",
        "DecimalField": _get_decimal_column,
        "DurationField": "interval",
        "FileField": "varchar(%(max_length)s)",
        "FilePathField": "varchar(%(max_length)s)",
        "FloatField": "double precision",
        "IntegerField": "integer",
        "BigIntegerField": "bigint",
        "IPAddressField": "inet",
        "GenericIPAddressField": "inet",
        "JSONField": "jsonb",
        "PositiveBigIntegerField": "bigint",
        "PositiveIntegerField": "integer",
        "PositiveSmallIntegerField": "smallint",
        "SlugField": "varchar(%(max_length)s)",
        "SmallAutoField": "smallint",
        "SmallIntegerField": "smallint",
        "TextField": "text",
        "TimeField": "time",
        "UUIDField": "uuid",
    }
    data_type_check_constraints = {
        "PositiveBigIntegerField": '"%(column)s" >= 0',
        "PositiveIntegerField": '"%(column)s" >= 0',
        "PositiveSmallIntegerField": '"%(column)s" >= 0',
    }
    data_types_suffix = {
        "AutoField": "GENERATED BY DEFAULT AS IDENTITY",
        "BigAutoField": "GENERATED BY DEFAULT AS IDENTITY",
        "SmallAutoField": "GENERATED BY DEFAULT AS IDENTITY",
    }
    operators = {
        "exact": "= %s",
        "iexact": "= UPPER(%s)",
        "contains": "LIKE %s",
        "icontains": "LIKE UPPER(%s)",
        "regex": "~ %s",
        "iregex": "~* %s",
        "gt": "> %s",
        "gte": ">= %s",
        "lt": "< %s",
        "lte": "<= %s",
        "startswith": "LIKE %s",
        "endswith": "LIKE %s",
        "istartswith": "LIKE UPPER(%s)",
        "iendswith": "LIKE UPPER(%s)",
    }

    # Pattern lookups whose right-hand side is an expression rather than a
    # plain string: the LIKE wildcards (\, %, _) in it are escaped in SQL.
    # str.format() is used because '%' is the LIKE wildcard.
    pattern_esc = (
        r"REPLACE(REPLACE(REPLACE({}, E'\\', E'\\\\'), E'%%', E'\\%%'), E'_', E'\\_')"
    )
    pattern_ops = {
        "contains": "LIKE '%%' || {} || '%%'",
        "icontains": "LIKE '%%' || UPPER({}) || '%%'",
        "startswith": "LIKE {} || '%%'",
        "istartswith": "LIKE UPPER({}) || '%%'",
        "endswith": "LIKE '%%' || {}",
        "iendswith": "LIKE '%%' || UPPER({})",
    }

    Database = dbapi
    SchemaEditorClass = DatabaseSchemaEditor
    # Classes instantiated in __init__().
    client_class = DatabaseClient
    creation_class = DatabaseCreation
    features_class = DatabaseFeatures
    introspection_class = DatabaseIntrospection
    ops_class = DatabaseOperations

    _named_cursor_idx = 0

    @property
    def pool(self):
        """Always None: the native driver's pool is this backend's pool.

        A DATABASES ``OPTIONS['pool']`` asks for a Python-side connection pool
        this backend would never draw from, and is refused by name instead.
        """
        if self.settings_dict["OPTIONS"].get("pool"):
            raise ImproperlyConfigured(
                "DATABASES OPTIONS['pool'] names a Python-side connection pool; "
                "this backend always pools natively (size it with POOL_SIZE)"
            )
        return None

    def close_pool(self) -> None:
        """Nothing to close here: the native pool belongs to the connection
        and is closed with it (``PgZigConnection.close``)."""

    def get_database_version(self) -> tuple[int, int]:
        """The server's (major, minor) version, e.g. 180003 → (18, 3)."""
        return divmod(self.pg_version, 10000)

    def get_connection_params(self) -> dict[str, str | int]:
        """Host, port, database, user and password from the settings dict.

        OPTIONS are read by ``get_new_connection`` itself; the keys it cannot
        honour are refused here, before any connection is attempted.
        """
        settings_dict = self.settings_dict
        options = settings_dict["OPTIONS"]
        # A NAME of None connects to the maintenance database 'postgres'.
        if settings_dict["NAME"] == "" and not options.get("service"):
            raise ImproperlyConfigured(
                "settings.DATABASES is improperly configured. "
                "Please supply the NAME or OPTIONS['service'] value."
            )
        if len(settings_dict["NAME"] or "") > self.ops.max_name_length():
            raise ImproperlyConfigured(
                f"The database name '{settings_dict['NAME']}' "
                f"({len(settings_dict['NAME'])} characters) is longer than "
                f"PostgreSQL's limit of {self.ops.max_name_length()} characters. "
                "Supply a shorter NAME in settings.DATABASES."
            )
        _refuse_unapplied_options(options)
        # Asked for first, so a pool request is refused before any connection.
        self.pool  # noqa: B018
        conn_params: dict[str, str | int] = {
            "dbname": (
                "postgres" if settings_dict["NAME"] is None else settings_dict["NAME"]
            )
        }
        if settings_dict["USER"]:
            conn_params["user"] = settings_dict["USER"]
        if settings_dict["PASSWORD"]:
            conn_params["password"] = settings_dict["PASSWORD"]
        if settings_dict["HOST"]:
            conn_params["host"] = settings_dict["HOST"]
        if settings_dict["PORT"]:
            conn_params["port"] = settings_dict["PORT"]
        return conn_params

    def get_new_connection(self, conn_params):
        """Open a PgZigConnection (a native pool) for these parameters."""
        options = self.settings_dict.get("OPTIONS", {})
        # With a connection service, an address the entry leaves out is the
        # service section's to supply; filling in localhost would win over it.
        default_host = "" if options.get("service") else "localhost"
        host = conn_params.get("host", default_host)
        port = conn_params.get("port", 5432)
        dbname = conn_params.get("dbname", "")
        user = conn_params.get("user", "")
        password = conn_params.get("password", "")

        options = self.settings_dict.get("OPTIONS", {})
        set_isolation_level = False
        try:
            isolation_level_value = options["isolation_level"]
        except KeyError:
            self.isolation_level = dbapi.IsolationLevel.READ_COMMITTED
        else:
            try:
                self.isolation_level = dbapi.IsolationLevel(isolation_level_value)
                set_isolation_level = True
            except ValueError:
                raise ImproperlyConfigured(
                    f"Invalid transaction isolation level {isolation_level_value} "
                    f"specified. Use one of the "
                    f"hyperdjango.db.dbapi.IsolationLevel values."
                )

        url_parameters = connection_url_parameters(options)
        if set_isolation_level:
            # A startup parameter, so it reaches every connection the native
            # pool opens. A `SET` after connect reached one pooled connection
            # (the one pinned for it) and every query that landed on another
            # ran at the server default.
            level = dbapi.ISOLATION_NAMES[self.isolation_level]
            _append_setting(
                url_parameters,
                f"-c default_transaction_isolation={_options_word(level)}",
            )
        role = assumed_role(options)
        if role is not None:
            # The same reason: the role is a startup parameter of every
            # connection the pool opens. A `SET ROLE` after connect ran on the
            # one pooled connection it happened to use, so every other
            # connection of the pool ran as the login role.
            _append_setting(url_parameters, f"-c role={role}")

        conn = PgZigConnection(
            host=host,
            port=int(port) if port else 5432,
            dbname=dbname,
            user=user,
            password=password,
            url_parameters=url_parameters,
        )
        conn.connect()

        if set_isolation_level:
            conn.isolation_level = self.isolation_level

        return conn

    def create_cursor(self, name=None) -> PgZigCursor | PgZigServerCursor:
        """A native cursor; a named one is a server-side DECLARE CURSOR.

        TIMESTAMPTZ values arrive as UTC-aware datetimes from the native
        decoder, so there is no per-cursor timezone to install.
        """
        return self.connection.cursor(name=name)

    def chunked_cursor(self) -> PgZigServerCursor:
        """A server-side cursor for ``QuerySet.iterator()``.

        The name carries the thread and the asyncio task (when there is one),
        so two iterations running at once never declare the same cursor.
        """
        self._named_cursor_idx += 1
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None
        task_ident = str(id(current_task)) if current_task else "sync"
        thread_ident = threading.current_thread().ident
        return self._cursor(
            name=f"_django_curs_{thread_ident}_{task_ident}_{self._named_cursor_idx}"
        )

    def make_debug_cursor(self, cursor):
        return CursorDebugWrapper(cursor, self)

    def _set_autocommit(self, autocommit):
        """Set autocommit mode on the pg.zig connection."""
        with self.wrap_database_errors:
            self.connection.autocommit = autocommit

    def _close(self):
        """Close the pg.zig connection."""
        if self.connection is not None:
            with self.wrap_database_errors:
                self.connection.close()
                self.connection = None

    def is_usable(self):
        """Check if the connection is still usable."""
        if self.connection is None:
            return False
        try:
            with self.connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            return True
        # blind-except: is_usable() is a liveness probe (Django contract) — any failure means the connection is not usable; it must return a bool, never propagate.
        except Exception:
            return False

    @contextmanager
    def _nodb_cursor(self) -> Iterator[PgZigCursor]:
        """A cursor on the maintenance database, or on the first configured
        PostgreSQL database when 'postgres' cannot be reached.

        Test database creation and deletion run here, away from the database
        being created or dropped. A server where the 'postgres' database is
        absent or refused still lets them run, against another configured
        database, and says so in the log.
        """
        cursor = None
        try:
            with super()._nodb_cursor() as cursor:
                yield cursor
        except dbapi.DatabaseError, WrappedDatabaseError:
            if cursor is not None:
                raise
            logger.warning(
                "could not connect to the 'postgres' database for test database "
                "setup; using the first configured PostgreSQL database instead"
            )
            for connection in connections.all():
                if (
                    connection.vendor == "postgresql"
                    and connection.settings_dict["NAME"] != "postgres"
                ):
                    conn = self.__class__(
                        {
                            **self.settings_dict,
                            "NAME": connection.settings_dict["NAME"],
                        },
                        alias=self.alias,
                    )
                    try:
                        with conn.cursor() as cursor:
                            yield cursor
                    finally:
                        conn.close()
                    break
            else:
                raise

    def _configure_timezone(self, connection):
        """Nothing to do: every pooled connection's session timezone is UTC.

        The native URL reader (``zig/src/dsn.zig``) sends ``timezone=UTC`` as
        a startup parameter of every connection the pool opens and refuses a
        URL asking for any other, because the TIMESTAMPTZ decoder labels what
        it receives as UTC. A ``SET TIME ZONE`` here would run on the one
        pooled connection the calling thread held at that moment, so a
        non-UTC ``timezone_name`` would give that connection alone a session
        timezone the driver does not decode for, while every other connection
        stayed UTC. Conversions to a configured zone are Django's own
        ``AT TIME ZONE`` expressions, which name the zone in the SQL.
        """
        return False

    def _configure_role(self, connection):
        """Nothing to do: OPTIONS ``assume_role`` is a startup parameter.

        ``get_new_connection`` puts it on the connection URL as ``-c role=``,
        so every pooled connection is opened as that role. A ``SET ROLE``
        here would reach one pooled connection only.
        """
        return False

    def _configure_connection(self, connection):
        """Per-connection configuration after connect: none remains.

        The timezone (``_configure_timezone``), the role (``_configure_role``)
        and the isolation level are startup parameters of every pooled
        connection. Called from init_connection_state; returns True only if a
        SET was executed (meaning a COMMIT is needed outside autocommit).
        """
        return self._configure_timezone(connection) or self._configure_role(connection)

    def init_connection_state(self):
        """Initialize connection state after connect.

        1. Check the database version (the base class).
        2. Configure the connection (timezone, role — both startup parameters).
        3. Register extension type OIDs (hstore, pgvector) for native decoding.
        4. Commit if a SET ran inside a transaction, so it persists.
        """
        super().init_connection_state()

        if self.connection is not None:
            needs_commit = self._configure_connection(self.connection)

            # A database without hstore or pgvector answers 0 — both are
            # optional, and there is simply no OID to register. A raise is
            # a catalogue that could not be read, which is not the same
            # answer and is not swallowed: every value of the type would
            # otherwise go undecoded for the life of the process.
            pool_h = self.connection._pool_handle
            if pool_h is not None:
                _db_register_extension_types(pool_h)

            if needs_commit and not self.get_autocommit():
                self.connection.commit()

    def check_constraints(self, table_names=None):
        """Check deferred constraints by setting them IMMEDIATE, then DEFERRED.

        A violation raises on the IMMEDIATE step and aborts the transaction,
        so the DEFERRED step is never attempted on an aborted transaction.
        """
        with self.cursor() as cursor:
            cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")

    @property
    def pg_version(self):
        """Return the PostgreSQL server version."""
        if hasattr(self, "_pg_version_override"):
            return self._pg_version_override
        with self.temporary_connection() as cursor:
            cursor.execute("SHOW server_version_num")
            return int(cursor.fetchone()[0])

    @pg_version.setter
    def pg_version(self, value):
        """Allow setting pg_version for testing."""
        self._pg_version_override = value


class CursorDebugWrapper(BaseCursorDebugWrapper):
    """The debug cursor, with COPY recorded in ``connection.queries`` too."""

    def copy(self, statement):
        with self.debug_sql(statement):
            return self.cursor.copy(statement)
