"""Where the platform installs a PostgreSQL extension: the search path's last schema.

An extension is a database-wide object — one ``pg_trgm`` per database — but its
operator classes, types and functions live in ONE schema, and a session sees
them only when that schema is on its ``search_path``. A bare ``CREATE EXTENSION
IF NOT EXISTS`` installs into the FIRST schema of the caller's path. On a
database whose sessions use different paths (a schema per tenant, a schema per
test file, each ending in the shared ``public``) that hands the extension to
whichever session asked first: every later session's ``IF NOT EXISTS`` finds it
installed and does nothing, its ``gin_trgm_ops`` / ``gist_int4_ops`` / ``vector``
then do not resolve ("operator class ... does not exist"), and dropping the
first session's schema with ``CASCADE`` takes the extension, and with it every
other schema's trigram indexes, exclusion constraints and vector columns.

So every extension the platform installs goes into the LAST ordinary schema of
the path — the one the paths of a shared database have in common. For the
ordinary database (``"$user", public``) that is ``public``, which is where a
bare statement put it anyway; for a path of one schema it is that schema, as
before; for ``tenant_x, public`` it is ``public``, visible to every tenant.
System schemas (``pg_catalog``, ``pg_temp``, ``information_schema``) named
explicitly on a path are never chosen. A path that names no schema that exists
gets the bare statement, so PostgreSQL's own refusal ("no schema has been
selected to create in") is what the caller sees.
"""

from __future__ import annotations

from typing import Final

from hyperdjango.sqlident import qi

#: The schema the platform installs extensions into, for the asking session:
#: the last existing, non-system schema of its search path, or NULL.
EXTENSION_SCHEMA_SQL: Final[str] = (
    "SELECT s FROM unnest(current_schemas(false)) WITH ORDINALITY AS p(s, i)"
    " WHERE s NOT LIKE 'pg\\_%' AND s <> 'information_schema'"
    " ORDER BY i DESC LIMIT 1"
)

# The dollar-quote tag of the stand-alone install block.
_DO_TAG: Final[str] = "$hyper_extension$"


def create_extension_statement(name: str, schema: str | None) -> str:
    """``CREATE EXTENSION IF NOT EXISTS name [SCHEMA schema]``, both quoted.

    ``schema`` is what :data:`EXTENSION_SCHEMA_SQL` returned for the session
    that will run the statement; ``None`` means its path has no schema to
    create in, and the bare statement lets PostgreSQL say so.
    """
    statement = f"CREATE EXTENSION IF NOT EXISTS {qi(name)}"
    return statement if schema is None else f"{statement} SCHEMA {qi(schema)}"


def install_extension_plpgsql(name: str) -> str:
    """A PL/pgSQL block statement installing ``name`` into the path's last schema.

    For DDL generated without a connection (a model's table, a migration, the
    guarded constraint block): the schema is chosen by the session that runs
    it, so the statement means the same thing on every database it is sent to.
    Usable inside another PL/pgSQL body; :func:`install_extension_ddl` wraps it
    to stand alone.
    """
    quoted = qi(name)
    # qi() refused anything but a bare ASCII identifier, so the name is safe
    # between single quotes as format()'s argument.
    return (
        f"DECLARE hyper_extension_schema text := ({EXTENSION_SCHEMA_SQL}); "
        "BEGIN "
        f"IF hyper_extension_schema IS NULL THEN CREATE EXTENSION IF NOT EXISTS {quoted}; "
        "ELSE EXECUTE format('CREATE EXTENSION IF NOT EXISTS %I SCHEMA %I', "
        f"'{name}', hyper_extension_schema); "
        "END IF; "
        "END;"
    )


def install_extension_ddl(name: str) -> str:
    """:func:`install_extension_plpgsql` as one stand-alone ``DO`` statement."""
    return f"DO {_DO_TAG} BEGIN {install_extension_plpgsql(name)} END {_DO_TAG}"
