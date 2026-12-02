"""Catalog and row reads the two operator surfaces share.

``hyper doctor`` and ``hyper orgs`` ask the database some of the same
questions — which tables hold organization API keys, when a stored key expiry
has passed, whether the role templates carry the permissions they declare —
and a question answered twice is a question that can be answered two
different ways. Each one lives here, once, and both surfaces call it.

Every read is bounded by construction: a catalog read touches the current
schema's rows only (``current_schema()`` / ``to_regclass``), and a row read
either counts or carries a ``LIMIT``. Nothing here writes.
"""

from dataclasses import dataclass

from hyperdjango.auth.user import Group, GroupPermission, Permission
from hyperdjango.database import Database
from hyperdjango.orgs.models import Organization
from hyperdjango.orgs.roles import display_role, role_group_name
from hyperdjango.orgs.service import ORG_ROLE_PERMISSIONS

#: The column type the key mixin declares ``expires_at`` as. A table whose
#: column is anything else was created by an older release (which stored it as
#: TEXT) and is reported by name rather than compared as text: ISO strings
#: with different offsets do not order as the instants they name.
EXPIRES_AT_TYPE = "timestamp with time zone"


@dataclass(slots=True, frozen=True)
class KeyTable:
    """One table in the current schema that holds organization API keys.

    Found from the catalog rather than from the application's model, because
    the doctor never imports the application: a table carrying a ``key_hash``
    column and a foreign key to the organizations table IS an organization key
    table, whatever class declared it.
    """

    table: str
    #: ``format_type`` of the ``expires_at`` column, which decides how an
    #: expiry is compared (see :func:`key_expired_sql`).
    expires_type: str


@dataclass(slots=True, frozen=True)
class RoleTemplateState:
    """Which role templates are absent, and which permissions the rest lack."""

    missing_roles: tuple[str, ...]
    gaps: tuple[str, ...]

    @property
    def complete(self) -> bool:
        return not self.missing_roles and not self.gaps


async def discover_api_key_tables(db: Database) -> tuple[KeyTable, ...]:
    """Every organization API-key table in the current schema, by name."""
    rows = await db.query(
        "SELECT c.relname AS tbl, format_type(e.atttypid, e.atttypmod) AS etype "
        "FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "JOIN pg_constraint k ON k.conrelid = c.oid AND k.contype = 'f' "
        "  AND k.confrelid = to_regclass($1) "
        "JOIN pg_attribute h ON h.attrelid = c.oid AND h.attname = 'key_hash' "
        "  AND NOT h.attisdropped "
        "JOIN pg_attribute e ON e.attrelid = c.oid AND e.attname = 'expires_at' "
        "  AND NOT e.attisdropped "
        "WHERE n.nspname = current_schema() "
        "  AND c.relkind IN ('r', 'p') "
        "GROUP BY c.relname, e.atttypid, e.atttypmod ORDER BY c.relname",
        Organization._meta.table,
    )
    return tuple(KeyTable(str(row["tbl"]), str(row["etype"])) for row in rows)


async def key_expiry_type(db: Database, table: str) -> str:
    """``format_type`` of one key table's ``expires_at`` column, or ``""``."""
    value = await db.query_val(
        "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
        "WHERE a.attrelid = to_regclass($1) AND a.attname = 'expires_at' "
        "AND NOT a.attisdropped",
        table,
    )
    return "" if value is None else str(value)


def key_expired_sql(expires_type: str, column: str, cutoff: str) -> str:
    """A SQL boolean: the key's stored expiry is before ``cutoff``.

    ``cutoff`` is a SQL expression (``now()`` or a bound ``$n`` timestamptz).
    NULL means "never expires".

    Raises:
        ValueError: the column is not TIMESTAMPTZ — a table an older release
            created with a TEXT expiry — which is a finding in itself and is
            reported by name.
    """
    if expires_type == EXPIRES_AT_TYPE:
        return f"({column} IS NOT NULL AND {column} < {cutoff})"
    raise ValueError(
        f"expires_at is stored as {expires_type or 'nothing'!r}; the API-key "
        f"mixin declares {EXPIRES_AT_TYPE}"
    )


async def read_role_templates(db: Database) -> RoleTemplateState:
    """Which seeded role templates are absent, and which permissions they lack.

    The roles are GLOBAL groups, so a role-named group owned by a tenant is a
    different row and must not be mistaken for the template.
    """
    group_table = Group._meta.table
    if not await db.query_val("SELECT to_regclass($1) IS NOT NULL", group_table):
        return RoleTemplateState(tuple(ORG_ROLE_PERMISSIONS), ())

    roles = list(ORG_ROLE_PERMISSIONS)
    rows = await db.query(
        f"SELECT g.name AS role, p.model_name || '.' || p.codename AS perm "  # noqa: S608 — table names from the models
        f"FROM {group_table} g "
        f"LEFT JOIN {GroupPermission._meta.table} gp ON gp.group_id = g.id "
        f"LEFT JOIN {Permission._meta.table} p ON p.id = gp.permission_id "
        f"WHERE g.tenant_id IS NULL AND g.name = ANY($1::text[])",
        [role_group_name(role) for role in roles],
    )
    held: dict[str, set[str]] = {}
    for row in rows:
        perm = row["perm"]
        role = display_role(str(row["role"]))
        held.setdefault(role, set())
        if perm is not None:
            held[role].add(str(perm))

    missing_roles = tuple(role for role in roles if role not in held)
    gaps: list[str] = []
    for role, expected in ORG_ROLE_PERMISSIONS.items():
        if role not in held:
            continue
        absent = sorted(set(expected) - held[role])
        if absent:
            gaps.append(f"{role} lacks {', '.join(absent)}")
    return RoleTemplateState(missing_roles, tuple(gaps))


__all__ = [
    "EXPIRES_AT_TYPE",
    "KeyTable",
    "RoleTemplateState",
    "discover_api_key_tables",
    "key_expired_sql",
    "key_expiry_type",
    "read_role_templates",
]
