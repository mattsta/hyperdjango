"""
HyperUltimateMigrationSystem — schema migration engine.

Best-of-all-worlds migration framework combining Django's autodetection,
Alembic's branching flexibility, and modern innovations:

- Live DB introspection (diff models vs ACTUAL database schema)
- Schema snapshots (periodic checkpoints for fast state reconstruction)
- Mandatory reversibility (every operation has forward + reverse SQL)
- Post-apply verification (introspect after apply to confirm DDL succeeded)
- Deployment safety analysis (flag table locks, suggest CONCURRENTLY)
- Dry-run with real SQL (show exact DDL before applying)
- Schema version pinning (startup check that DB >= app requirement)

Usage:
    hyper makemigrations     # Diff models vs live DB, generate migration
    hyper migrate            # Apply pending migrations
    hyper showmigrations     # List applied/pending migrations
    hyper db snapshot        # Save current schema as checkpoint
    hyper db verify          # Verify models match live DB
    hyper db drift           # Detect schema drift from expected state
"""

import contextlib
import json as _stdlib_json
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Final

from hyperdjango import graphorder
from hyperdjango.canonical import content_digest
from hyperdjango.clock import utc_now
from hyperdjango.constraints import (
    CompiledCheck,
    CompiledExclude,
    add_check_not_valid_sql,
    add_constraint_sql,
    exclusion_violation_sql,
    foreign_key_clause,
    is_derived_check_name,
    is_derived_exclude_name,
    render_sql_literal,
    row_label_sql,
    unique_clause,
)
from hyperdjango.database import (
    _classify_call,
    _db_conn_acquire,
    _db_conn_release,
    _db_query,
)
from hyperdjango.db.pgzig_connection import (
    DatabaseError,
    is_already_exists,
    is_row_constraint_violation,
    is_unique_violation,
)
from hyperdjango.digits import ascii_digits
from hyperdjango.extension_ddl import install_extension_ddl
from hyperdjango.graphorder import GraphCycle
from hyperdjango.hierarchy import (
    AcyclicGuard,
    drop_acyclic_guard_sql,
    is_acyclic_guard_name,
)
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import advisory_key_sql
from hyperdjango.lockwait import execute_bounded_ddl
from hyperdjango.logging import logger
from hyperdjango.models import (
    Index,
    ManyToManyField,
    Model,
    _annotation_is_nullable,
    _annotation_pg_key,
    _auto_pk_sql_type,
    _column_default_sql,
    _declared_column,
    _field_to_sql_type,
    _fk_column_sql_type,
    _generate_index_ddl,
    _index_ddl_name,
    acyclic_guard,
    create_table_for_model,
    declared_annotations,
    foreign_key_scope,
    foreign_key_target,
    model_check_constraints,
    model_comments,
    model_schema_objects,
    model_triggers,
)
from hyperdjango.native import fast_json_loads
from hyperdjango.pgtypes import INTEGER_COLUMN_RANGES
from hyperdjango.query import _model_registry
from hyperdjango.schema_objects import SqlView
from hyperdjango.sqlident import IdentifierError, qi, validate_type
from hyperdjango.table_comments import CommentDrift, TableComments
from hyperdjango.table_storage import (
    StorageDrift,
    TableStorage,
    parse_reloptions,
    storage_drift,
)
from hyperdjango.table_triggers import (
    TableTrigger,
    drop_trigger_sql,
    is_framework_trigger_name,
)
from hyperdjango.unlogged_sequences import logged_sequences_sql
from hyperdjango.validation.core.fields import FieldInfo

# ─── Data Structures ───────────────────────────────────────────────────────────


@dataclass
class DbColumn:
    """Column as introspected from PostgreSQL system catalogs."""

    name: str
    type_name: str  # e.g. "int4", "varchar", "text", "timestamptz"
    type_display: str  # normalized display: "INTEGER", "TEXT", etc.
    nullable: bool
    has_default: bool
    default_expr: str | None  # e.g. "nextval('users_id_seq'::regclass)"
    is_serial: bool  # True if default is nextval(...)
    char_max_length: int | None  # from information_schema for varchar
    comment: str | None = None  # col_description(): COMMENT ON COLUMN
    # The column's type as ``format_type`` names it when that type is a
    # PostgreSQL enum (``jorbstate``), else None. A model never declares one —
    # an enum field is TEXT held by a derived CHECK — so a live enum column is
    # a table an older release (or another tool) created.
    enum_type: str | None = None


@dataclass
class DbConstraint:
    """Constraint as introspected from PostgreSQL."""

    name: str
    type: str  # 'p' (PK), 'f' (FK), 'u' (UNIQUE), 'c' (CHECK), 'x' (EXCLUDE)
    columns: list[str]
    fk_table: str | None = None
    fk_columns: list[str] | None = None
    # Normalized FK ON DELETE action ("CASCADE", "SET NULL", "RESTRICT",
    # "SET DEFAULT") or None for NO ACTION. FK constraints only.
    fk_on_delete: str | None = None
    # The columns a SET NULL / SET DEFAULT action writes when it names them
    # (PostgreSQL 15's column list, ``confdelsetcols``); None when it writes
    # every column of the key. FK constraints only.
    fk_set_columns: list[str] | None = None
    # pg_get_constraintdef() text — ``CHECK ((seats >= 0))`` — for a CHECK or
    # EXCLUDE constraint, so a DROP of it can be reversed. Those two only.
    definition: str | None = None
    # False for a constraint added NOT VALID and never validated: it binds new
    # writes, and the rows that were there when it was added are unexamined.
    validated: bool = True
    # False for a UNIQUE ... NULLS NOT DISTINCT (its index's
    # ``indnullsnotdistinct``): a NULL in the key collides with a NULL.
    # True for every other constraint.
    nulls_distinct: bool = True


@dataclass
class DbIndex:
    """Index as introspected from PostgreSQL (non-constraint indexes).

    ``columns`` is every column the index stores, key columns first and then
    the ``INCLUDE`` ones; ``key_count`` says where the keys end. ``options``
    holds each key column's ``pg_index.indoption`` bits (1 = DESC,
    2 = NULLS FIRST). ``predicate`` is the partial index's WHERE clause as
    PostgreSQL deparses it, and ``definition`` the whole ``pg_get_indexdef``
    text. The introspected fields default to "unknown" so a snapshot loaded
    from JSON, which records none of them, is never read as a definition to
    compare against.
    """

    name: str
    columns: list[str]
    unique: bool
    definition: str | None = None  # full CREATE INDEX statement
    method: str = ""
    key_count: int = 0
    options: tuple[int, ...] = ()
    predicate: str | None = None
    has_expressions: bool = False


@dataclass(frozen=True, slots=True)
class DbDependentView:
    """A view (or materialized view) that reads a table's columns.

    ``columns`` are the table's columns it reads, directly or through another
    view; ``depth`` is 1 for a view over the table, n for one over a view of
    depth n-1 — so dropping in descending and creating in ascending depth
    never meets a view another still depends on. PostgreSQL changes the type
    of no column such a view reads.
    """

    name: str
    schema: str
    materialized: bool
    columns: tuple[str, ...]
    depth: int

    def label(self, table_schema: str) -> str:
        """How a refusal names it: kind and name, the schema when it is not
        the table's."""
        kind = "materialized view" if self.materialized else "view"
        name = (
            self.name if self.schema == table_schema else f"{self.schema}.{self.name}"
        )
        return f"{kind} {name}"


@dataclass
class DbTable:
    """Complete table as introspected from PostgreSQL."""

    name: str
    columns: dict[str, DbColumn] = field(default_factory=dict)
    constraints: list[DbConstraint] = field(default_factory=list)
    indexes: list[DbIndex] = field(default_factory=list)
    # Names of the user-defined (not constraint-internal) triggers on the table.
    triggers: list[str] = field(default_factory=list)
    # The table's storage parameters as ``pg_class.reloptions`` holds them
    # (``"fillfactor=85"``); empty when it has none.
    reloptions: tuple[str, ...] = ()
    # obj_description(): the table's COMMENT ON TABLE.
    comment: str | None = None
    # The views reading the table's columns (``DbDependentView``), and the
    # schema the table is in; a snapshot read from JSON records neither.
    dependent_views: list[DbDependentView] = field(default_factory=list)
    schema: str = ""

    @property
    def column_comments(self) -> frozendict[str, str | None]:
        return frozendict({name: col.comment for name, col in self.columns.items()})

    @property
    def storage_options(self) -> frozendict[str, str]:
        return parse_reloptions(list(self.reloptions))

    def get_pk_columns(self) -> list[str]:
        for con in self.constraints:
            if con.type == "p":
                return con.columns
        return []

    def get_fk_constraints(self) -> list[DbConstraint]:
        return [c for c in self.constraints if c.type == "f"]

    def get_unique_constraints(self) -> list[DbConstraint]:
        return [c for c in self.constraints if c.type == "u"]

    def get_check_constraints(self) -> list[DbConstraint]:
        """The CHECK and EXCLUDE constraints — the kinds ``Meta.constraints``
        declares, matched against the model by name."""
        return [c for c in self.constraints if c.type in ("c", "x")]


@dataclass
class ModelColumn:
    """Column derived from a Model class definition."""

    name: str
    type_sql: str  # "INTEGER", "TEXT", "TIMESTAMPTZ", etc.
    nullable: bool
    is_pk: bool
    is_auto: bool  # SERIAL
    is_unique: bool
    has_index: bool
    default_sql: str | None  # SQL literal default
    foreign_key: str | None  # target table name
    on_delete: str | None = None  # FK action: "CASCADE", "SET NULL", "RESTRICT", ...
    # The JSON type every value of a JSON column holds, from its annotation:
    # "object" for a dict, "array" for a list/tuple/set; None when the column
    # is not JSON or its annotation admits any JSON value.
    json_shape: str | None = None
    # The row-scope column the foreign key is keyed together with
    # (``models.foreign_key_scope``): ``(tenant_id, col) REFERENCES
    # target (tenant_id, key)``. None for a single-column key.
    fk_scope: str | None = None
    # Field(renamed_from=...): the name this column had in an earlier
    # release. A live table holding that name and not this one is brought
    # forward by RENAME COLUMN (``declared_renames``), never by DROP + ADD.
    renamed_from: str | None = None

    def fk_columns(self) -> tuple[str, ...]:
        """The columns of this column's foreign key, in key order."""
        return (self.name,) if self.fk_scope is None else (self.fk_scope, self.name)


@dataclass
class ModelSchema:
    """Schema derived from a Model class."""

    table: str
    columns: dict[str, ModelColumn]
    m2m_tables: list[
        dict[str, str]
    ]  # [{junction_table, source_col, target_col, source_table, target_table}]
    _model: type | None = None  # Reference to model class for metadata access
    # Meta.unique_together — composite UNIQUE constraints as column-name tuples.
    unique_together: list[tuple[str, ...]] = field(default_factory=list)
    # The unique_together keys declared Unique(..., nulls_distinct=False).
    nulls_not_distinct: frozenset[tuple[str, ...]] = frozenset()
    # Meta.indexes — declarative composite/partial/GIN/expression Index objects.
    meta_indexes: list = field(default_factory=list)
    # CHECK and EXCLUDE constraints — Meta.constraints, the enum/bounds-derived
    # checks and mixin-derived exclusions, as the CREATE TABLE states them
    # (``model_check_constraints``).
    checks: list[CompiledCheck | CompiledExclude] = field(default_factory=list)
    # The trigger ``Meta.acyclic_parent`` installs (``acyclic_guard``); None
    # when the table is not a declared hierarchy.
    acyclic_guard: AcyclicGuard | None = None
    # The row triggers Meta.append_only, Meta.change_token and Meta.counters
    # install (``model_triggers``), each named by its whole definition.
    triggers: tuple[TableTrigger, ...] = ()
    # Meta.unlogged and Meta.storage: how the table is kept.
    unlogged: bool = False
    storage: TableStorage | None = None
    # Meta.comment and each Field(description=...) (``model_comments``).
    comments: TableComments | None = None
    # Meta.views — the views this model declares (``hyperdjango.schema_objects``).
    views: tuple[SqlView, ...] = ()

    def declared_uniques(self) -> list[tuple[tuple[str, ...], bool]]:
        """Every UNIQUE key the model declares, with its NULL rule: each
        ``Field(unique=True)`` column that is not the key (NULLs distinct), then
        each composite key (``Meta.unique_together`` and ``Unique``), as
        ``(columns, nulls_distinct)``."""
        keys: list[tuple[tuple[str, ...], bool]] = [
            ((name,), True)
            for name, column in self.columns.items()
            if column.is_unique and not column.is_pk
        ]
        keys.extend(
            (tuple(ut), tuple(ut) not in self.nulls_not_distinct)
            for ut in self.unique_together
        )
        return keys


@dataclass
class SchemaSnapshot:
    """Complete database schema at a point in time."""

    tables: dict[str, DbTable]
    migration_id: str | None = None
    timestamp: str | None = None
    checksum: str | None = None

    def to_dict(self) -> dict[str, str | dict | None]:
        result = {
            "migration_id": self.migration_id,
            "timestamp": self.timestamp,
            "checksum": self.checksum,
            "tables": {},
        }
        for tname, table in self.tables.items():
            result["tables"][tname] = {
                "columns": {
                    cname: {
                        "type_name": col.type_name,
                        "type_display": col.type_display,
                        "nullable": col.nullable,
                        "has_default": col.has_default,
                        "default_expr": col.default_expr,
                        "is_serial": col.is_serial,
                        "char_max_length": col.char_max_length,
                    }
                    for cname, col in table.columns.items()
                },
                "constraints": [
                    {
                        "name": c.name,
                        "type": c.type,
                        "columns": c.columns,
                        "fk_table": c.fk_table,
                        "fk_columns": c.fk_columns,
                        "definition": c.definition,
                        "nulls_distinct": c.nulls_distinct,
                    }
                    for c in table.constraints
                ],
                "indexes": [
                    {"name": i.name, "columns": i.columns, "unique": i.unique}
                    for i in table.indexes
                ],
            }
            if table.triggers:
                result["tables"][tname]["triggers"] = list(table.triggers)
            if table.reloptions:
                result["tables"][tname]["reloptions"] = list(table.reloptions)
            if table.comment is not None:
                result["tables"][tname]["comment"] = table.comment
            for cname, col in table.columns.items():
                if col.comment is not None:
                    result["tables"][tname]["columns"][cname]["comment"] = col.comment
        return result

    @classmethod
    def from_dict(cls, data: dict) -> SchemaSnapshot:
        tables = {}
        for tname, tdata in data.get("tables", {}).items():
            columns = {}
            for cname, cdata in tdata.get("columns", {}).items():
                columns[cname] = DbColumn(
                    name=cname,
                    type_name=cdata["type_name"],
                    type_display=cdata["type_display"],
                    nullable=cdata["nullable"],
                    has_default=cdata["has_default"],
                    default_expr=cdata.get("default_expr"),
                    is_serial=cdata.get("is_serial", False),
                    char_max_length=cdata.get("char_max_length"),
                    comment=cdata.get("comment"),
                )
            constraints = [
                DbConstraint(
                    name=c["name"],
                    type=c["type"],
                    columns=c["columns"],
                    fk_table=c.get("fk_table"),
                    fk_columns=c.get("fk_columns"),
                    definition=c.get("definition"),
                    nulls_distinct=c.get("nulls_distinct", True),
                )
                for c in tdata.get("constraints", [])
            ]
            indexes = [
                DbIndex(name=i["name"], columns=i["columns"], unique=i["unique"])
                for i in tdata.get("indexes", [])
            ]
            tables[tname] = DbTable(
                name=tname,
                columns=columns,
                constraints=constraints,
                indexes=indexes,
                triggers=list(tdata.get("triggers", [])),
                reloptions=tuple(tdata.get("reloptions", ())),
                comment=tdata.get("comment"),
            )
        return cls(
            tables=tables,
            migration_id=data.get("migration_id"),
            timestamp=data.get("timestamp"),
            checksum=data.get("checksum"),
        )

    def compute_checksum(self) -> str:
        """Deterministic hash of schema state for drift detection: the
        content digest of the snapshot (:mod:`hyperdjango.canonical`)."""
        self.checksum = content_digest(self.to_dict(), length=16)
        return self.checksum


# ─── Operations ────────────────────────────────────────────────────────────────


_CONFDELTYPE_TO_ACTION = frozendict(
    {
        "a": None,  # NO ACTION (default)
        "r": "RESTRICT",
        "c": "CASCADE",
        "n": "SET NULL",
        "d": "SET DEFAULT",
    }
)


def _normalize_on_delete(action: str | None) -> str | None:
    """Normalize an ON DELETE action for drift comparison.

    Maps ``None`` and ``"NO ACTION"`` (the PostgreSQL default) to ``None`` so a
    model that omits ``on_delete`` compares equal to a DB FK with the default
    action. Everything else is upper-cased and whitespace-collapsed.
    """
    if action is None:
        return None
    norm = " ".join(action.upper().split())
    if norm in ("", "NO ACTION"):
        return None
    return norm


# A bare SQL numeric literal: optional sign, digits, optional fraction and
# exponent. Used only to decide whether a quoted default is a number wearing
# quotes PostgreSQL put on it.
_NUMERIC_LITERAL_RE = immortal(re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"))


def _normalize_default(expr: str | None) -> str | None:
    """Normalize a column DEFAULT expression for drift comparison.

    The model emits a bare SQL literal (``'foo'``, ``5``, ``TRUE``) while
    PostgreSQL introspection returns the stored expression with an explicit
    type cast (``'foo'::text``, ``true``). To compare the two without churn:

    - ``None``/empty → ``None`` (no default).
    - A trailing ``::type`` cast is stripped (``'foo'::character varying`` →
      ``'foo'``).
    - Quotes around a NUMERIC literal are dropped. PostgreSQL stores a positive
      numeric default as it was written (``5``) but a NEGATIVE one as a quoted
      literal with a cast (``DEFAULT -1`` comes back ``'-1'::integer``), while
      the model side writes ``-1`` either way. Without this, every column with a
      negative default read as drift on every run — a ``SET DEFAULT`` to the
      value the column already had, emitted again the next time. Both sides get
      the same normalization, so this can only ever make a matching pair match;
      a genuinely different number still differs.
    - The keywords ``TRUE``/``FALSE``/``NULL`` are lower-cased so casing can't
      cause spurious drift; string-literal case is otherwise preserved.
    """
    if expr is None:
        return None
    s = expr.strip()
    if s == "":
        return None
    # Strip a trailing type cast (possibly repeated), leaving the value.
    while True:
        idx = s.rfind("::")
        if idx == -1:
            break
        tail = s[idx + 2 :].strip()
        if tail and all(c.isalnum() or c in ' _[](),"' for c in tail):
            s = s[:idx].strip()
        else:
            break
    if len(s) >= 3 and s[0] == "'" and s[-1] == "'":
        inner = s[1:-1]
        if _NUMERIC_LITERAL_RE.fullmatch(inner):
            s = inner
    if s.lower() in ("true", "false", "null"):
        return s.lower()
    return s


#: Validate + double-quote a PostgreSQL identifier (table/column) for DDL, under
#: the name this module has always used for it. It IS ``sqlident.qi``: the
#: migration engine, the ORM's DDL generator and the ORM's compiled statements
#: all quote through that one function, so there is a single answer to "what is a
#: legal column name" and a reserved word (``user``, ``order``, ``group``, …)
#: means the same thing to all three. Rejects control chars, over-length (>63)
#: and non-identifier characters rather than blindly quoting what it is handed.
_qi = qi


def _open_dollar_tag(text: str) -> str | None:
    """Return the currently-open dollar-quote tag in ``text``, or None.

    Scans for ``$tag$ ... $tag$`` (and bare ``$$ ... $$``) pairs and reports
    whether the text ends *inside* an unclosed dollar-quoted string. Used by
    the migration statement splitter so a ``;`` inside a function/DO body
    (``CREATE FUNCTION ... $$ ... ; ... $$;``) is not mistaken for the end of
    the statement.
    """
    i, n = 0, len(text)
    tag: str | None = None
    while i < n:
        if tag is None:
            if text[i] == "$":
                j = text.find("$", i + 1)
                if j != -1:
                    inner = text[i + 1 : j]
                    # $$ (empty) or $ident$ — a valid dollar-quote tag.
                    if inner == "" or inner.isidentifier():
                        tag = text[i : j + 1]
                        i = j + 1
                        continue
            i += 1
        else:
            idx = text.find(tag, i)
            if idx == -1:
                return tag  # unclosed — still inside the dollar body
            i = idx + len(tag)
            tag = None
    return tag


def _open_single_quote(text: str) -> bool:
    """Return True if ``text`` ends INSIDE an unclosed single-quoted string literal.

    Mirrors ``_open_dollar_tag`` but for apostrophe-delimited literals, so the
    migration splitter does not treat a ``;`` inside a multi-line ``'...;\\n...'``
    string as a statement terminator. ``''`` is an escaped quote (stays inside the
    string). Dollar-quoted bodies and ``--`` line comments are skipped so their
    apostrophes cannot corrupt the tracked state.
    """
    i, n = 0, len(text)
    in_str = False
    dollar_tag: str | None = None
    while i < n:
        ch = text[i]
        if dollar_tag is not None:
            # Inside a $tag$ body: scan to its close; apostrophes here are body text.
            idx = text.find(dollar_tag, i)
            if idx == -1:
                return False  # ends inside a dollar body, not a single-quote string
            i = idx + len(dollar_tag)
            dollar_tag = None
            continue
        if in_str:
            if ch == "'":
                if i + 1 < n and text[i + 1] == "'":
                    i += 2  # escaped '' — still inside the string
                    continue
                in_str = False
            i += 1
            continue
        # Neither inside a string nor a dollar body.
        if ch == "'":
            in_str = True
            i += 1
            continue
        if ch == "$":
            j = text.find("$", i + 1)
            if j != -1:
                inner = text[i + 1 : j]
                if inner == "" or inner.isidentifier():
                    dollar_tag = text[i : j + 1]
                    i = j + 1
                    continue
            i += 1
            continue
        if ch == "-" and i + 1 < n and text[i + 1] == "-":
            nl = text.find("\n", i)
            if nl == -1:
                return False  # `-- comment` runs to EOF; not inside a string
            i = nl + 1
            continue
        i += 1
    return in_str


def _line_code_before_comment(line: str, in_str: bool = False) -> str:
    """Return ``line`` with a trailing ``-- ...`` line comment removed.

    Only a ``--`` that is NOT inside a single-quoted string literal starts a
    comment (dollar-quoted bodies are handled by the caller before this runs).
    Used so a statement terminator is still recognized when a generated line
    ends ``INSERT ...; -- note`` — without this the ``;`` is missed and the
    statement wrongly merges with the next one.

    ``in_str`` seeds the scanner with whether this line BEGINS inside an open
    single-quoted string (carried across lines by the caller via
    ``_open_single_quote``), so a ``--`` inside a multi-line string literal is
    not mistaken for a comment.
    """
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if in_str:
            if ch == "'":
                if i + 1 < n and line[i + 1] == "'":
                    i += 2  # escaped '' inside the string
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
        elif ch == "-" and i + 1 < n and line[i + 1] == "-":
            return line[:i]
        i += 1
    return line


@dataclass
class Operation:
    """Base migration operation — every operation MUST produce forward and reverse SQL."""

    def up_sql(self) -> str:
        raise NotImplementedError("Subclass must implement this method")

    def down_sql(self) -> str:
        raise NotImplementedError("Subclass must implement this method")

    def safety_warnings(self, table_row_count: int | None = None) -> list[str]:
        """Return deployment safety warnings for this operation."""
        return []

    def description(self) -> str:
        return self.__class__.__name__


@dataclass
class CreateTable(Operation):
    table: str
    columns: list[ModelColumn] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)  # raw SQL constraint clauses
    # Extensions the constraints need (btree_gist under an exclusion keyed by a
    # plain column), installed ahead of the CREATE TABLE into the search
    # path's last schema, where every session of a shared database sees them.
    extensions: list[str] = field(default_factory=list)
    # Meta.unlogged and Meta.storage, as ``generate_ddl_for_model`` states
    # them, so a migrated table is kept as a set-up one is.
    unlogged: bool = False
    storage: TableStorage | None = None
    comments: TableComments | None = None

    def up_sql(self) -> str:
        installs = "".join(
            f"{install_extension_ddl(ext)};\n" for ext in self.extensions
        )
        documented = (
            ""
            if self.comments is None
            else "".join(
                f"\n{statement};"
                for statement in self.comments.drift(
                    None,
                    frozendict({name: None for name in self.comments.column_comments}),
                ).statements()
            )
        )
        return installs + self._create_sql() + documented

    def _create_sql(self) -> str:
        parts = []
        pk_columns = [col for col in self.columns if col.is_pk]
        is_composite_pk = len(pk_columns) > 1

        for col in self.columns:
            col_sql = f"  {_qi(col.name)} "
            if col.is_auto:
                col_sql += "SERIAL" if col.type_sql == "INTEGER" else "BIGSERIAL"
            else:
                col_sql += col.type_sql
            # For composite PKs, use a table-level PRIMARY KEY constraint instead
            if col.is_pk and not is_composite_pk:
                col_sql += " PRIMARY KEY"
            elif not col.nullable:
                col_sql += " NOT NULL"
            if col.is_unique and not col.is_pk:
                col_sql += " UNIQUE"
            if col.default_sql is not None and not col.is_auto:
                col_sql += f" DEFAULT {col.default_sql}"
            if col.foreign_key and col.fk_scope is None:
                ref_table, ref_col = foreign_key_target(col.foreign_key)
                col_sql += f" REFERENCES {_qi(ref_table)}({_qi(ref_col)})"
                if col.on_delete:
                    col_sql += f" ON DELETE {col.on_delete}"
            parts.append(col_sql)

        # Composite PK: add table-level PRIMARY KEY constraint
        if is_composite_pk:
            pk_names = ", ".join(_qi(col.name) for col in pk_columns)
            parts.append(f"  PRIMARY KEY ({pk_names})")

        for con in self.constraints:
            parts.append(f"  {con}")
        # Foreign keys keyed with the row scope are table-level clauses.
        for col in self.columns:
            if col.foreign_key and col.fk_scope is not None:
                parts.append(f"  {foreign_key_clause_of(col)}")
        cols = ",\n".join(parts)
        unlogged = "UNLOGGED " if self.unlogged else ""
        storage = self.storage.with_clause() if self.storage is not None else ""
        return (
            f"CREATE {unlogged}TABLE IF NOT EXISTS {_qi(self.table)} "
            f"(\n{cols}\n){storage};"
        )

    def down_sql(self) -> str:
        return f"DROP TABLE IF EXISTS {_qi(self.table)} CASCADE;"

    def description(self) -> str:
        return f"Create table {self.table}"


@dataclass
class DropTable(Operation):
    table: str
    # For reversibility, store the CREATE TABLE SQL
    create_sql: str = ""

    def up_sql(self) -> str:
        return f"DROP TABLE IF EXISTS {_qi(self.table)} CASCADE;"

    def down_sql(self) -> str:
        return self.create_sql or f"-- Cannot recreate {self.table} (no schema stored)"

    def safety_warnings(self, table_row_count=None) -> list[str]:
        warnings = ["DROP TABLE is destructive — all data will be lost"]
        if table_row_count and table_row_count > 0:
            warnings.append(f"Table has {table_row_count} rows")
        return warnings

    def description(self) -> str:
        return f"Drop table {self.table}"


@dataclass
class AddColumn(Operation):
    table: str
    column: str
    type_sql: str
    nullable: bool = True
    default_sql: str | None = None
    foreign_key: str | None = None
    on_delete: str | None = None
    fk_scope: str | None = None

    def up_sql(self) -> str:
        sql = f"ALTER TABLE {_qi(self.table)} ADD COLUMN {_qi(self.column)} {self.type_sql}"
        if not self.nullable:
            if self.default_sql is not None:
                sql += f" NOT NULL DEFAULT {self.default_sql}"
            else:
                sql += " NOT NULL"
        if self.default_sql is not None and self.nullable:
            sql += f" DEFAULT {self.default_sql}"
        if self.foreign_key and self.fk_scope is None:
            ref_table, ref_col = foreign_key_target(self.foreign_key)
            sql += f" REFERENCES {_qi(ref_table)}({_qi(ref_col)})"
            if self.on_delete:
                sql += f" ON DELETE {self.on_delete}"
        elif self.foreign_key:
            # Keyed with the row scope: the key is a table constraint, added
            # in the same statement as the column.
            key = ModelColumn(
                name=self.column,
                type_sql=self.type_sql,
                nullable=self.nullable,
                is_pk=False,
                is_auto=False,
                is_unique=False,
                has_index=False,
                default_sql=None,
                foreign_key=self.foreign_key,
                on_delete=self.on_delete,
                fk_scope=self.fk_scope,
            )
            sql += (
                f", ADD CONSTRAINT "
                f"{_qi(foreign_key_name(self.table, self.column, self.fk_scope))} "
                f"{foreign_key_clause_of(key)}"
            )
        return sql + ";"

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} DROP COLUMN IF EXISTS {_qi(self.column)};"
        )

    def safety_warnings(self, table_row_count=None) -> list[str]:
        warnings = []
        if not self.nullable and self.default_sql is None:
            warnings.append(
                f"Adding NOT NULL column '{self.column}' without DEFAULT "
                f"requires table rewrite. Suggestion:\n"
                f"  1. ADD COLUMN ... NULL\n"
                f"  2. UPDATE {self.table} SET {self.column} = <value>\n"
                f"  3. ALTER COLUMN {self.column} SET NOT NULL"
            )
        if table_row_count and table_row_count > 1_000_000:
            warnings.append(
                f"Table has {table_row_count:,} rows — ALTER TABLE may lock for extended time"
            )
        return warnings

    def description(self) -> str:
        return f"Add column {self.table}.{self.column} ({self.type_sql})"


@dataclass
class DropColumn(Operation):
    table: str
    column: str
    # For reversibility
    type_sql: str = "TEXT"
    nullable: bool = True
    default_sql: str | None = None
    # The columns the same diff adds while this one is dropped: the shape an
    # undeclared rename leaves (``undeclared_rename_candidates``), whatever
    # their types. Empty when the diff adds none.
    rename_candidates: tuple[str, ...] = ()

    def up_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} DROP COLUMN IF EXISTS {_qi(self.column)};"
        )

    def down_sql(self) -> str:
        sql = f"ALTER TABLE {_qi(self.table)} ADD COLUMN {_qi(self.column)} {self.type_sql}"
        if not self.nullable:
            sql += " NOT NULL"
        if self.default_sql:
            sql += f" DEFAULT {self.default_sql}"
        return sql + ";"

    def safety_warnings(self, table_row_count=None) -> list[str]:
        warnings = [f"Dropping column {self.column} — data will be lost"]
        if len(self.rename_candidates) == 1:
            (new,) = self.rename_candidates
            warnings.append(
                f"{self.table}.{new} is added as {self.column} is dropped: if it "
                f"is {self.column} renamed, declare Field(renamed_from="
                f"{self.column!r}) on {new} and the column is renamed with its "
                "rows (then converted, when its type changed)"
            )
        elif self.rename_candidates:
            warnings.append(
                f"{self.table} adds {', '.join(self.rename_candidates)} as "
                f"{self.column} is dropped: if one of them is {self.column} "
                f"renamed, declare Field(renamed_from={self.column!r}) on it and "
                "the column is renamed with its rows (then converted, when its "
                "type changed)"
            )
        return warnings

    def description(self) -> str:
        return f"Drop column {self.table}.{self.column}"


@dataclass
class RenameColumn(Operation):
    """Rename a column in place — preserves the column's data.

    Emitted when the model declares the rename (``Field(renamed_from=...)``,
    read by :func:`declared_renames`) — by ``makemigrations`` and the schema
    repair alike. A DROP+ADD would both fail (the ADD of a NOT NULL column on
    a populated table) AND discard the old column's data; ``ALTER TABLE ...
    RENAME COLUMN`` keeps it.
    """

    table: str
    old_name: str
    new_name: str

    def up_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} "
            f"RENAME COLUMN {_qi(self.old_name)} TO {_qi(self.new_name)};"
        )

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} "
            f"RENAME COLUMN {_qi(self.new_name)} TO {_qi(self.old_name)};"
        )

    def description(self) -> str:
        return f"Rename column {self.table}.{self.old_name} to {self.new_name}"


@dataclass
class AlterColumnType(Operation):
    """Change a column's type, converting each value the platform's way.

    The ``USING`` expression comes from :func:`column_conversion` — the one
    table of conversions — so a generated migration and a schema repair
    convert a column identically (a text expiry's empty string becomes NULL
    in both). A pair that table does not know falls back to a plain cast,
    which is what an operator writing a migration by hand has asked for.
    """

    table: str
    column: str
    old_type: str
    new_type: str
    # The PostgreSQL enum type the live column is (``format_type``'s name for
    # it, as the catalog spells it), else None. Such a column converts by
    # :func:`enum_column_conversion` — every label is text — and the reverse
    # casts the text back to that type.
    enum_type: str | None = None

    @staticmethod
    def _using(column: str, from_type: str, to_type: str) -> str:
        conversion = column_conversion(from_type, to_type)
        if conversion is not None:
            return conversion.using_sql(column)
        return f"{_qi(column)}::{to_type}"

    def up_sql(self) -> str:
        new_type = validate_type(self.new_type, source="AlterColumnType")
        if self.enum_type is not None:
            conversion = enum_column_conversion(self.enum_type, new_type)
            using = (
                conversion.using_sql(self.column)
                if conversion is not None
                else f"{_qi(self.column)}::text::{new_type}"
            )
        else:
            using = self._using(self.column, self.old_type, new_type)
        return (
            f"ALTER TABLE {_qi(self.table)} "
            f"ALTER COLUMN {_qi(self.column)} TYPE {new_type} USING {using};"
        )

    def down_sql(self) -> str:
        if self.enum_type is not None:
            # The catalog's own spelling of a type it holds (format_type
            # quotes what needs quoting), not a declaration to validate.
            return (
                f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} "
                f"TYPE {self.enum_type} USING {_qi(self.column)}::text::"
                f"{self.enum_type};"
            )
        old_type = validate_type(self.old_type, source="AlterColumnType")
        using = self._using(self.column, self.new_type, old_type)
        return (
            f"ALTER TABLE {_qi(self.table)} "
            f"ALTER COLUMN {_qi(self.column)} TYPE {old_type} USING {using};"
        )

    def safety_warnings(self, table_row_count=None) -> list[str]:
        warnings = ["Changing column type requires table rewrite"]
        if table_row_count and table_row_count > 100_000:
            warnings.append(
                f"Table has {table_row_count:,} rows — consider:\n"
                f"  1. Add new column with new type\n"
                f"  2. Backfill data\n"
                f"  3. Drop old column\n"
                f"  4. Rename new column"
            )
        return warnings

    def description(self) -> str:
        return (
            f"Change {self.table}.{self.column} from {self.old_type} to {self.new_type}"
        )


@dataclass
class DropDeclaredView(Operation):
    """Drop a declared view (``Meta.views``) before a column it reads changes
    type — PostgreSQL changes no type of a column a view reads; the
    :class:`CreateDeclaredView` after the conversion brings it back as
    declared. The reverse creates it as declared."""

    view: SqlView

    def up_sql(self) -> str:
        return f"DROP VIEW IF EXISTS {_qi(self.view.name)};"

    def down_sql(self) -> str:
        return self.view.create_sql() + ";"

    def description(self) -> str:
        return f"Drop view {self.view.name} around a conversion of a column it reads"


@dataclass
class CreateDeclaredView(Operation):
    """Create a declared view again, as declared, after the conversion of a
    column it reads (:class:`DropDeclaredView`)."""

    view: SqlView

    def up_sql(self) -> str:
        return self.view.create_sql() + ";"

    def down_sql(self) -> str:
        return f"DROP VIEW IF EXISTS {_qi(self.view.name)};"

    def description(self) -> str:
        return f"Create view {self.view.name} again as declared"


@dataclass
class AlterColumnNullable(Operation):
    table: str
    column: str
    nullable: bool  # new nullable state

    def up_sql(self) -> str:
        if self.nullable:
            return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} DROP NOT NULL;"
        return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} SET NOT NULL;"

    def down_sql(self) -> str:
        if self.nullable:
            return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} SET NOT NULL;"
        return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} DROP NOT NULL;"

    def safety_warnings(self, table_row_count=None) -> list[str]:
        if not self.nullable:
            return [
                "SET NOT NULL requires scanning all rows. Ensure no NULLs exist first."
            ]
        return []

    def description(self) -> str:
        state = "nullable" if self.nullable else "NOT NULL"
        return f"Set {self.table}.{self.column} to {state}"


@dataclass
class AlterColumnDefault(Operation):
    table: str
    column: str
    new_default: str | None  # None means DROP DEFAULT
    old_default: str | None = None

    def up_sql(self) -> str:
        if self.new_default is None:
            return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} DROP DEFAULT;"
        return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} SET DEFAULT {self.new_default};"

    def down_sql(self) -> str:
        if self.old_default is None:
            return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} DROP DEFAULT;"
        return f"ALTER TABLE {_qi(self.table)} ALTER COLUMN {_qi(self.column)} SET DEFAULT {self.old_default};"

    def description(self) -> str:
        if self.new_default is None:
            return f"Drop default on {self.table}.{self.column}"
        return f"Set default on {self.table}.{self.column} to {self.new_default}"


@dataclass
class AddConstraint(Operation):
    table: str
    name: str
    sql_clause: (
        str  # e.g. "UNIQUE (email)" or "FOREIGN KEY (author_id) REFERENCES users(id)"
    )

    def up_sql(self) -> str:
        return f"ALTER TABLE {_qi(self.table)} ADD CONSTRAINT {_qi(self.name)} {self.sql_clause};"

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} DROP CONSTRAINT IF EXISTS {_qi(self.name)};"
        )

    def description(self) -> str:
        return f"Add constraint {self.name} on {self.table}"


@dataclass
class DropConstraint(Operation):
    table: str
    name: str
    sql_clause: str = ""  # for reversibility

    def up_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} DROP CONSTRAINT IF EXISTS {_qi(self.name)};"
        )

    def down_sql(self) -> str:
        if self.sql_clause:
            return f"ALTER TABLE {_qi(self.table)} ADD CONSTRAINT {_qi(self.name)} {self.sql_clause};"
        return f"-- Cannot recreate constraint {self.name} (definition not stored)"

    def description(self) -> str:
        return f"Drop constraint {self.name} on {self.table}"


@dataclass
class AddCheckConstraint(Operation):
    """Add a CHECK or EXCLUDE constraint to an existing table.

    A validated check refuses to be added over rows that violate it, and the
    refusal names the constraint, the table and how many rows — see
    :func:`hyperdjango.constraints.add_check_sql`. Only a check declared
    ``validate=False`` is added ``NOT VALID``. An exclusion constraint is
    refused over overlapping rows, naming them by primary key
    (:func:`hyperdjango.constraints.add_exclude_sql`).
    """

    check: CompiledCheck | CompiledExclude

    def up_sql(self) -> str:
        return add_constraint_sql(self.check)

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.check.table)} "
            f"DROP CONSTRAINT IF EXISTS {_qi(self.check.name)};"
        )

    def safety_warnings(self, table_row_count=None) -> list[str]:
        if table_row_count and self.check.validate:
            kind = "EXCLUDE" if isinstance(self.check, CompiledExclude) else "CHECK"
            return [
                f"Adding {kind} {self.check.name} scans {table_row_count} rows of "
                f"{self.check.table} under an ACCESS EXCLUSIVE lock"
            ]
        return []

    def description(self) -> str:
        kind = "exclusion" if isinstance(self.check, CompiledExclude) else "check"
        return f"Add {kind} constraint {self.check.name} on {self.check.table}"


@dataclass
class AddAcyclicGuard(Operation):
    """Install a hierarchy table's cycle-refusing trigger (``Meta.acyclic_parent``).

    Installing it examines no row: it refuses NEW cycles from then on. A cycle
    already in the table stays until an operator breaks it; every recursive
    walk the platform runs over the table stops at it (see
    :mod:`hyperdjango.hierarchy`).
    """

    guard: AcyclicGuard

    def up_sql(self) -> str:
        return self.guard.create_sql() + ";"

    def down_sql(self) -> str:
        return drop_acyclic_guard_sql(self.guard.table, self.guard.name) + ";"

    def description(self) -> str:
        return (
            f"Add hierarchy guard {self.guard.name} on "
            f"{self.guard.table}.{self.guard.parent}"
        )


@dataclass
class DropAcyclicGuard(Operation):
    """Remove a hierarchy guard the model no longer declares (or declares
    differently — a changed guard is a new name)."""

    table: str
    name: str

    def up_sql(self) -> str:
        return drop_acyclic_guard_sql(self.table, self.name) + ";"

    def down_sql(self) -> str:
        return (
            f"-- Cannot recreate hierarchy guard {self.name} (its model "
            f"declaration is gone)"
        )

    def description(self) -> str:
        return f"Drop hierarchy guard {self.name} on {self.table}"


@dataclass
class AddTableTrigger(Operation):
    """Install a row trigger the model's Meta declares (a counter, the
    append-only guard, the change token).

    The statement creates the function and the trigger only when they are not
    there, and drops the declaration's previous trigger on the table in the
    same statement, so a changed counter is swapped without a moment in which
    it is kept twice or not at all. Installing one examines no row: a counter
    added to a table that already holds children starts from the column's
    current value (``reconcile_counters`` sets it to the children).
    """

    trigger: TableTrigger

    def up_sql(self) -> str:
        return self.trigger.create_sql() + ";"

    def down_sql(self) -> str:
        return drop_trigger_sql(self.trigger.table, self.trigger.name) + ";"

    def description(self) -> str:
        return f"Add trigger {self.trigger.name} on {self.trigger.table}"


@dataclass
class SetSequencesLogged(Operation):
    """Make the sequences an UNLOGGED table owns LOGGED, after its CREATE:
    its ids then survive a standby's promotion (an unlogged sequence that
    reached the standby through WAL comes back zero-filled --
    hyperdjango.unlogged_sequences). Reads the catalog first; a no-op when
    there is none. Nothing to undo: the table's DROP takes them."""

    table: str

    def up_sql(self) -> str:
        return logged_sequences_sql(self.table) + ";"

    def down_sql(self) -> str:
        return f"-- Sequences of {self.table}: dropped with the table"

    def description(self) -> str:
        return f"Make the sequences of unlogged table {self.table} logged"


@dataclass
class DropTableTrigger(Operation):
    """Remove a row trigger the model no longer declares in that form."""

    table: str
    name: str

    def up_sql(self) -> str:
        return drop_trigger_sql(self.table, self.name) + ";"

    def down_sql(self) -> str:
        return f"-- Cannot recreate trigger {self.name} (its model declaration is gone)"

    def description(self) -> str:
        return f"Drop trigger {self.name} on {self.table}"


@dataclass
class SetComments(Operation):
    """Give a table the comments its model declares and it lacks (or holds
    otherwise). COMMENT rewrites nothing; the previous text is kept so the
    change reverses."""

    drift: CommentDrift
    previous_table: str | None = None
    previous_columns: frozendict[str, str | None] = field(default_factory=frozendict)

    def up_sql(self) -> str:
        return ";\n".join(self.drift.statements()) + ";"

    def down_sql(self) -> str:
        table = _qi(self.drift.table)
        out: list[str] = []
        if self.drift.table_comment is not None:
            out.append(
                f"COMMENT ON TABLE {table} IS {_comment_literal(self.previous_table)}"
            )
        out.extend(
            f"COMMENT ON COLUMN {table}.{_qi(column)} IS "
            f"{_comment_literal(self.previous_columns[column])}"
            for column in self.drift.column_comments
        )
        return ";\n".join(out) + ";"

    def description(self) -> str:
        return self.drift.describe()


def _comment_literal(text: str | None) -> str:
    return "NULL" if text is None else render_sql_literal(text)


@dataclass
class AlterTableStorage(Operation):
    """Bring a table's storage parameters to its ``Meta.storage``.

    ``ALTER TABLE ... SET (...)`` / ``RESET (...)`` rewrite no row and take a
    SHARE UPDATE EXCLUSIVE lock, which conflicts with no read or write (only
    with VACUUM and other DDL), so the repair runs it on a live table. The
    parameters the table held before are kept, so the change reverses.
    """

    table: str
    drift: StorageDrift
    previous: frozendict[str, str] = field(default_factory=frozendict)

    def up_sql(self) -> str:
        return ";\n".join(self.drift.statements(_qi(self.table))) + ";"

    def down_sql(self) -> str:
        restore = {
            name: self.previous[name]
            for name in (*self.drift.set_options, *self.drift.reset_options)
            if name in self.previous
        }
        clear = tuple(
            name for name in self.drift.set_options if name not in self.previous
        )
        back = StorageDrift(set_options=frozendict(restore), reset_options=clear)
        return ";\n".join(back.statements(_qi(self.table))) + ";"

    def description(self) -> str:
        return f"Set storage of {self.table}: {self.drift.describe()}"


@dataclass
class CreateIndex(Operation):
    table: str
    name: str
    columns: list[str] = field(default_factory=list)
    unique: bool = False
    concurrently: bool = False

    def up_sql(self) -> str:
        unique = "UNIQUE " if self.unique else ""
        conc = "CONCURRENTLY " if self.concurrently else ""
        cols = ", ".join(_qi(c) for c in self.columns)
        return f"CREATE {unique}INDEX {conc}{_qi(self.name)} ON {_qi(self.table)} ({cols});"

    def down_sql(self) -> str:
        return f"DROP INDEX IF EXISTS {_qi(self.name)};"

    def safety_warnings(self, table_row_count=None) -> list[str]:
        if not self.concurrently and table_row_count and table_row_count > 100_000:
            return [
                f"CREATE INDEX blocks writes on {self.table}. "
                f"Consider CREATE INDEX CONCURRENTLY."
            ]
        return []

    def description(self) -> str:
        return f"Create index {self.name} on {self.table}({', '.join(self.columns)})"


@dataclass
class DropIndex(Operation):
    name: str
    # For reversibility
    table: str = ""
    columns: list[str] = field(default_factory=list)
    unique: bool = False
    # The live index's ``pg_get_indexdef`` text, when the drop knows it: the
    # reverse creates exactly that index.
    definition: str | None = None

    def up_sql(self) -> str:
        return f"DROP INDEX IF EXISTS {_qi(self.name)};"

    def down_sql(self) -> str:
        if self.definition is not None:
            return f"{self.definition};"
        if self.table and self.columns:
            unique = "UNIQUE " if self.unique else ""
            cols = ", ".join(self.columns)
            return f"CREATE {unique}INDEX {self.name} ON {self.table} ({cols});"
        return f"-- Cannot recreate index {self.name} (definition not stored)"

    def description(self) -> str:
        return f"Drop index {self.name}"


@dataclass
class RebuildIndex(Operation):
    """Replace a live index whose definition is not the model's, keeping its name.

    ``CREATE INDEX IF NOT EXISTS`` matches by name only, so an index created
    under a name the model still declares, but with other columns, another
    uniqueness or another partial-index predicate, stays exactly as it was
    created — and the invariant the model now states (a unique name among the
    keys NOT superseded, say) is enforced as the OLD one. The rebuild drops
    the live index and creates the declared one in one transaction
    (:meth:`statements`), so a declaration existing rows refuse leaves the old
    index in place and raises.
    """

    table: str
    name: str
    create_sql: str
    previous: str
    reason: str
    # The declaration ``create_sql`` was generated from: what a repair reads
    # to know the columns the index needs and whether existing rows share a
    # key under it.
    index: Index

    def statements(self) -> tuple[str, str]:
        return (f"DROP INDEX IF EXISTS {_qi(self.name)}", self.create_sql)

    def up_sql(self) -> str:
        drop, create = self.statements()
        return f"{drop};\n{create};"

    def down_sql(self) -> str:
        return f"DROP INDEX IF EXISTS {_qi(self.name)};\n{self.previous};"

    def description(self) -> str:
        return f"Rebuild index {self.name} on {self.table} ({self.reason})"


@dataclass
class CreateDeclaredIndex(Operation):
    """Create one ``Meta.indexes`` entry, as ``_generate_index_ddl`` states it.

    Carries the declaration, not just its SQL, so the schema repair can tell
    which columns the index needs and whether it is UNIQUE over rows that
    already share a key — both refused by name before the CREATE runs.
    """

    table: str
    index: Index

    @property
    def name(self) -> str:
        return _index_ddl_name(self.table, self.index)

    def up_sql(self) -> str:
        ddl = _generate_index_ddl(self.table, self.index)
        return ddl if ddl.rstrip().endswith(";") else ddl + ";"

    def down_sql(self) -> str:
        return f"DROP INDEX IF EXISTS {_qi(self.name)};"

    def description(self) -> str:
        return f"Create index {self.name} on {self.table}"


# PostgreSQL's identifier limit (NAMEDATALEN - 1).
_MAX_NAME = 63


def default_constraint_name(table: str, columns: tuple[str, ...], label: str) -> str:
    """The name PostgreSQL gives a constraint a CREATE TABLE declares unnamed.

    ``<table>_<col>_<col>_<label>`` — ``key`` for UNIQUE, ``fkey`` for a
    foreign key — shortened the way PostgreSQL's ``makeObjectName`` shortens
    it past 63 characters: one character at a time off whichever of the table
    and column parts is longer. A constraint the repair adds carries the name a
    freshly created table has, so code that names a constraint (a unique
    violation mapped to its refusal) reads the same on both.
    """
    first = table
    second = "_".join(columns)
    available = _MAX_NAME - len(label) - 2
    while len(first) + len(second) > available:
        if len(first) > len(second):
            first = first[:-1]
        else:
            second = second[:-1]
    return f"{first}_{second}_{label}"


@dataclass
class AddForeignKey(Operation):
    """Add a foreign key to a populated table without holding writes off it.

    ``NOT VALID`` first — a brief lock, and every write from then on is held
    to the key — and ``VALIDATE CONSTRAINT`` second, which examines the rows
    already there under a lock that lets writes continue. ``replaces`` names a
    live key on the column that this one supersedes (another ``ON DELETE``
    action); it is dropped in the same transaction as the ``NOT VALID`` add,
    so the column is never without one.
    """

    table: str
    name: str
    column: str
    target_table: str
    target_column: str
    on_delete: str | None = None
    replaces: str | None = None
    # The row-scope column the key is keyed together with (``(scope,
    # column) REFERENCES target (scope, target_column)``), or None.
    scope: str | None = None

    def clause(self) -> str:
        if self.scope is None:
            return foreign_key_clause(
                (self.column,), self.target_table, (self.target_column,), self.on_delete
            )
        return foreign_key_clause(
            (self.scope, self.column),
            self.target_table,
            (self.scope, self.target_column),
            self.on_delete,
            (self.column,),
        )

    def add_statements(self) -> tuple[str, ...]:
        add = (
            f"ALTER TABLE {_qi(self.table)} ADD CONSTRAINT {_qi(self.name)} "
            f"{self.clause()} NOT VALID"
        )
        if self.replaces is None:
            return (add,)
        drop = (
            f"ALTER TABLE {_qi(self.table)} DROP CONSTRAINT IF EXISTS "
            f"{_qi(self.replaces)}"
        )
        return (drop, add)

    def validate_sql(self) -> str:
        return f"ALTER TABLE {_qi(self.table)} VALIDATE CONSTRAINT {_qi(self.name)}"

    def up_sql(self) -> str:
        return ";\n".join((*self.add_statements(), self.validate_sql())) + ";"

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} DROP CONSTRAINT IF EXISTS {_qi(self.name)};"
        )

    def description(self) -> str:
        verb = "Replace" if self.replaces is not None else "Add"
        scoped = "" if self.scope is None else f" (keyed with {self.scope})"
        return (
            f"{verb} foreign key {self.name} on {self.table}.{self.column} -> "
            f"{self.target_table}.{self.target_column}{scoped}"
        )


def foreign_key_name(table: str, column: str, scope: str | None = None) -> str:
    """The name of the foreign key on ``table.column``: PostgreSQL's own.

    The one name every producer gives it — the one a CREATE TABLE's inline
    ``REFERENCES`` (or, keyed with the row scope, its table-level ``FOREIGN
    KEY (tenant_id, column)``) gets, and so the one every freshly created
    table carries; ``makemigrations``, a cycle-broken CREATE TABLE and the
    schema repair all write it.
    """
    columns = (column,) if scope is None else (scope, column)
    return default_constraint_name(table, columns, "fkey")


def foreign_key_clause_of(column: ModelColumn) -> str:
    """The table-level FOREIGN KEY clause ``column`` declares — single-column,
    or keyed with its row scope and nulling only itself on ``SET NULL``."""
    target_table, target_column = foreign_key_target(column.foreign_key or "")
    targets = (
        (target_column,)
        if column.fk_scope is None
        else (column.fk_scope, target_column)
    )
    return foreign_key_clause(
        column.fk_columns(),
        target_table,
        targets,
        _normalize_on_delete(column.on_delete),
        (column.name,) if column.fk_scope is not None else (),
    )


def foreign_key_action_drifts(column: ModelColumn, live: DbConstraint) -> bool:
    """Whether the live key's ``ON DELETE`` differs from the one ``column``
    declares — the action, and for a key keyed with the row scope the columns
    a ``SET NULL`` writes (all of them would null the row's organization).

    A column that does not state ``on_delete`` does not manage the action.
    """
    if column.on_delete is None:
        return False
    action = _normalize_on_delete(column.on_delete)
    if _normalize_on_delete(live.fk_on_delete) != action:
        return True
    if action not in ("SET NULL", "SET DEFAULT"):
        return False
    wanted = [column.name] if column.fk_scope is not None else None
    return (live.fk_set_columns or None) != wanted


def legacy_foreign_key_name(table: str, column: str) -> str:
    """The name ``makemigrations`` once gave a foreign key, which the repair
    renames to ``foreign_key_name`` wherever it finds it — as the catalog
    holds it, cut to PostgreSQL's identifier length."""
    return f"fk_{table}_{column}"[:_MAX_NAME]


def unique_constraint_name(table: str, columns: tuple[str, ...]) -> str:
    """The name of the UNIQUE constraint over ``columns``: PostgreSQL's own.

    The one name every producer gives it — the one a CREATE TABLE's inline
    ``UNIQUE`` (a column's, or ``Meta.unique_together``'s table-level clause)
    gets, and so the one every freshly created table carries; ``makemigrations``
    and the schema repair both write it.
    """
    return default_constraint_name(table, columns, "key")


def legacy_unique_constraint_name(table: str, columns: tuple[str, ...]) -> str:
    """The name ``makemigrations`` once gave a UNIQUE constraint, which it and
    the repair rename to ``unique_constraint_name`` wherever they find it — as
    the catalog holds it, cut to PostgreSQL's identifier length."""
    return f"uq_{table}_{'_'.join(columns)}"[:_MAX_NAME]


@dataclass
class RenameConstraint(Operation):
    """Rename a constraint in place; its definition and its rows are untouched."""

    table: str
    name: str
    new_name: str

    def up_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} RENAME CONSTRAINT {_qi(self.name)} "
            f"TO {_qi(self.new_name)};"
        )

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} RENAME CONSTRAINT {_qi(self.new_name)} "
            f"TO {_qi(self.name)};"
        )

    def description(self) -> str:
        return f"Rename constraint {self.name} on {self.table} to {self.new_name}"


@dataclass
class RenameIndex(Operation):
    """Rename an index in place; its definition and its entries are untouched."""

    table: str
    name: str
    new_name: str

    def up_sql(self) -> str:
        return f"ALTER INDEX {_qi(self.name)} RENAME TO {_qi(self.new_name)};"

    def down_sql(self) -> str:
        return f"ALTER INDEX {_qi(self.new_name)} RENAME TO {_qi(self.name)};"

    def description(self) -> str:
        return f"Rename index {self.name} on {self.table} to {self.new_name}"


# A declared column rename and the renames it carries with it: the names
# PostgreSQL (or ``index=True``) derived from the old column name.
type ColumnRenameOp = RenameColumn | RenameConstraint | RenameIndex


@dataclass
class ValidateConstraint(Operation):
    """Examine the existing rows against a constraint added ``NOT VALID``.

    ``condition_sql`` is a CHECK's condition — what the repair counts the
    offending rows by when the validation is refused; None for a foreign key.
    """

    table: str
    name: str
    condition_sql: str | None = None

    def up_sql(self) -> str:
        return f"ALTER TABLE {_qi(self.table)} VALIDATE CONSTRAINT {_qi(self.name)};"

    def down_sql(self) -> str:
        return f"-- Validating {self.name} on {self.table} has nothing to undo"

    def description(self) -> str:
        return f"Validate constraint {self.name} on {self.table}"


@dataclass
class AddUniqueConstraint(Operation):
    """Add a UNIQUE constraint, or replace one keyed on the same columns in another order.

    ``replaces`` names the live constraint this one supersedes; the new one is
    created and the old one dropped in one transaction, so the rows are never
    without the uniqueness either states. When the two share a name — the
    same columns, a different NULL rule — the old one is dropped first; the
    DROP holds the table's ACCESS EXCLUSIVE lock to COMMIT, so no other writer
    sees the table between the two.

    ``nulls_distinct=False`` writes ``UNIQUE NULLS NOT DISTINCT``.
    """

    table: str
    name: str
    columns: tuple[str, ...]
    replaces: str | None = None
    nulls_distinct: bool = True

    def statements(self) -> tuple[str, ...]:
        add = (
            f"ALTER TABLE {_qi(self.table)} ADD CONSTRAINT {_qi(self.name)} "
            f"{unique_clause(self.columns, self.nulls_distinct)}"
        )
        if self.replaces is None:
            return (add,)
        drop = f"ALTER TABLE {_qi(self.table)} DROP CONSTRAINT {_qi(self.replaces)}"
        if self.replaces == self.name:
            return (drop, add)
        return (add, drop)

    def up_sql(self) -> str:
        return ";\n".join(self.statements()) + ";"

    def down_sql(self) -> str:
        return (
            f"ALTER TABLE {_qi(self.table)} DROP CONSTRAINT IF EXISTS {_qi(self.name)};"
        )

    def description(self) -> str:
        cols = ", ".join(self.columns)
        nulls = "" if self.nulls_distinct else " NULLS NOT DISTINCT"
        if self.replaces is not None:
            return f"Replace unique {self.replaces} on {self.table} with {self.name}{nulls} ({cols})"
        return f"Add unique {self.name}{nulls} on {self.table} ({cols})"


@dataclass
class CreateVectorIndex(Operation):
    """Create a pgvector index (HNSW or IVFFlat) for similarity search."""

    table: str
    column: str
    index_type: str = "hnsw"  # "hnsw" or "ivfflat"
    index_ops: str = "vector_cosine_ops"
    lists: int = 100  # IVFFlat-only: number of lists
    m: int = 16  # HNSW-only: max connections per layer
    ef_construction: int = 64  # HNSW-only: construction search width

    def up_sql(self) -> str:
        name = f"idx_{self.table}_{self.column}_{self.index_type}"
        if self.index_type == "hnsw":
            return (
                f"CREATE INDEX {_qi(name)} ON {_qi(self.table)} "
                f"USING hnsw ({_qi(self.column)} {self.index_ops}) "
                f"WITH (m = {self.m}, ef_construction = {self.ef_construction});"
            )
        return (
            f"CREATE INDEX {_qi(name)} ON {_qi(self.table)} "
            f"USING ivfflat ({_qi(self.column)} {self.index_ops}) "
            f"WITH (lists = {self.lists});"
        )

    def down_sql(self) -> str:
        name = f"idx_{self.table}_{self.column}_{self.index_type}"
        return f"DROP INDEX IF EXISTS {_qi(name)};"

    def description(self) -> str:
        return f"Create {self.index_type} vector index on {self.table}.{self.column}"


@dataclass
class RunSQL(Operation):
    """Custom SQL operation — MUST provide both forward and reverse SQL."""

    forward: str
    reverse: str
    _description: str = "Run custom SQL"

    def up_sql(self) -> str:
        return self.forward

    def down_sql(self) -> str:
        return self.reverse

    def description(self) -> str:
        return self._description


@dataclass
class RunPython(Operation):
    """Data migration operation — runs Python code with DB access.

    Both forward and reverse functions are REQUIRED for reversibility.
    Functions receive (db) as argument and should use db.execute/db.query.

    Usage in migration file (Python, not SQL):
        async def forwards(db):
            rows = await db.query("SELECT id, name FROM users")
            for row in rows:
                await db.execute(
                    "UPDATE users SET slug = $1 WHERE id = $2",
                    row['name'].lower().replace(' ', '-'), row['id'],
                )

        async def backwards(db):
            await db.execute("UPDATE users SET slug = NULL")
    """

    forward_func: Any = None
    reverse_func: Any = None
    _description: str = "Run Python data migration"

    def up_sql(self) -> str:
        return f"-- {self._description} (Python code, not SQL)"

    def down_sql(self) -> str:
        return f"-- Reverse: {self._description} (Python code, not SQL)"

    async def apply(self, db):
        """Execute the forward function."""
        if self.forward_func:
            await self.forward_func(db)

    async def revert(self, db):
        """Execute the reverse function."""
        if self.reverse_func:
            await self.reverse_func(db)

    def description(self) -> str:
        return self._description


# ─── Type Mapping ──────────────────────────────────────────────────────────────

# pg_catalog type name → normalized DDL type
PG_TYPE_NORMALIZE = frozendict(
    {
        "int2": "SMALLINT",
        "int4": "INTEGER",
        "int8": "BIGINT",
        "float4": "REAL",
        "float8": "DOUBLE PRECISION",
        "bool": "BOOLEAN",
        "text": "TEXT",
        "varchar": "VARCHAR",
        "bpchar": "CHAR",
        "timestamptz": "TIMESTAMPTZ",
        "timestamp": "TIMESTAMP",
        "date": "DATE",
        "time": "TIME",
        "timetz": "TIMETZ",
        "interval": "INTERVAL",
        "uuid": "UUID",
        "bytea": "BYTEA",
        "numeric": "NUMERIC",
        "money": "MONEY",
        "json": "JSON",
        "jsonb": "JSONB",
        "inet": "INET",
        "cidr": "CIDR",
        "xml": "XML",
        "vector": "VECTOR",
    }
)

# Types that are equivalent for diffing purposes
TYPE_EQUIVALENTS = frozendict(
    {
        "INTEGER": {"INTEGER", "INT", "INT4"},
        "BIGINT": {"BIGINT", "INT8"},
        "SMALLINT": {"SMALLINT", "INT2"},
        "DOUBLE PRECISION": {"DOUBLE PRECISION", "FLOAT8"},
        "REAL": {"REAL", "FLOAT4"},
        "BOOLEAN": {"BOOLEAN", "BOOL"},
        "TEXT": {"TEXT"},
        "TIMESTAMPTZ": {"TIMESTAMPTZ", "TIMESTAMP WITH TIME ZONE"},
        "TIMESTAMP": {"TIMESTAMP", "TIMESTAMP WITHOUT TIME ZONE"},
        "VECTOR": {"VECTOR"},
    }
)


def _types_equivalent(type_a: str, type_b: str) -> bool:
    """Check if two SQL type strings are semantically equivalent."""
    a = type_a.upper().strip()
    b = type_b.upper().strip()
    if a == b:
        return True
    # Two arrays are the same type when their elements are.
    if a.endswith("[]") and b.endswith("[]"):
        return _types_equivalent(a[:-2], b[:-2])
    # Check VARCHAR with length
    if a.startswith("VARCHAR") and b.startswith("VARCHAR"):
        return a == b
    # A bare VECTOR (dimension unknown to one side) matches any VECTOR(n);
    # two sized vectors must agree on the dimension.
    if a.startswith("VECTOR") and b.startswith("VECTOR"):
        if a == "VECTOR" or b == "VECTOR":
            return True
        return a == b
    # Check equivalence groups
    for group in TYPE_EQUIVALENTS.values():
        if a in group and b in group:
            return True
    # SERIAL is equivalent to INTEGER with nextval default
    if (a == "SERIAL" and b == "INTEGER") or (a == "INTEGER" and b == "SERIAL"):
        return True
    return bool(
        a == "BIGSERIAL" and b == "BIGINT" or a == "BIGINT" and b == "BIGSERIAL"
    )


def _normalize_pg_type(
    type_name: str,
    char_max_length: int | None = None,
    atttypmod: int | None = None,
) -> str:
    """Normalize a pg_catalog type name to a DDL type.

    ``atttypmod`` is the raw ``pg_attribute.atttypmod`` and lets us recover a
    type modifier that pg_catalog does not expose as a distinct type name:

    - ``vector(N)`` — pgvector stores the dimension directly in atttypmod
      (no VARHDRSZ offset). Without decoding it, an ``embedding vector(8)``
      column introspects as bare ``VECTOR`` and diffs unequal against the
      model's ``VECTOR(8)`` → a spurious ``ALTER COLUMN ... TYPE vector(8)`` on
      every makemigrations plus a false ``hyper db verify`` mismatch.
    - ``numeric(p, s)`` — precision/scale are packed into atttypmod
      (``((p << 16) | s) + VARHDRSZ``). Recovering them keeps a
      ``Decimal(max_digits=10, decimal_places=2)`` column idempotent.
    """
    # An array type's catalog name is its element's with a leading underscore
    # (``_int4``); the DDL spells it as the element's type and ``[]``, which is
    # what a model's ``db_type="integer[]"`` declares.
    if type_name.startswith("_"):
        return _normalize_pg_type(type_name[1:], char_max_length) + "[]"
    # pgvector: atttypmod is the dimension when a size was specified (else -1).
    if type_name == "vector":
        if atttypmod is not None and atttypmod > 0:
            return f"VECTOR({atttypmod})"
        return "VECTOR"
    # numeric: precision/scale packed into atttypmod (minus the 4-byte VARHDRSZ).
    if type_name == "numeric" and atttypmod is not None and atttypmod > 0:
        tm = atttypmod - 4
        precision = (tm >> 16) & 0xFFFF
        scale = tm & 0xFFFF
        if scale:
            return f"NUMERIC({precision}, {scale})"
        return f"NUMERIC({precision})"
    norm = PG_TYPE_NORMALIZE.get(type_name, type_name.upper())
    if norm == "VARCHAR" and char_max_length:
        return f"VARCHAR({char_max_length})"
    if norm == "CHAR" and char_max_length:
        return f"CHAR({char_max_length})"
    return norm


# ─── Column type conversions ──────────────────────────────────────────────────
#
# The ONE table of how a live column of one type becomes a column of another.
# Both writers of ``ALTER COLUMN ... TYPE`` read it: a generated migration
# (``AlterColumnType``) and the schema repair a startup runs. A pair that is not
# here is not converted by anything — the repair refuses it by name and an
# operator decides — because a cast PostgreSQL happens to accept is not the
# same thing as a conversion that keeps what each value meant.


@dataclass(frozen=True, slots=True)
class TypeConversion:
    """How a live column of ``source`` type becomes ``target``, and which rows can.

    ``using`` is the ``ALTER COLUMN ... TYPE ... USING`` expression and
    ``convertible`` a boolean expression that is true for a row whose value
    converts; both are templates over ``{col}``, the quoted column.

    A text parse into a zoned type reads a time written without a zone in the
    session's zone, and every connection the driver opens is a UTC session
    (it refuses any other ``TimeZone``) — so a zone-less time converts as UTC,
    which is how the platform always read one.
    """

    source: str
    target: str
    using: str
    convertible: str = "TRUE"

    def using_sql(self, column: str) -> str:
        return self.using.format(col=_qi(column))

    def convertible_sql(self, column: str) -> str:
        return self.convertible.format(col=_qi(column))

    @property
    def always_converts(self) -> bool:
        return self.convertible == "TRUE"


# The kinds a text column holds its values as.
_TEXT_TYPES = frozenset({"TEXT", "VARCHAR", "CHAR"})
# Types whose text form parses back to the same value: a text column holding
# them converts by parsing, and a column of them converts to text by rendering.
_TEXT_ROUND_TRIP = frozenset(
    {
        "TIMESTAMPTZ",
        "TIMESTAMP",
        "DATE",
        "TIME",
        "TIMETZ",
        "INTERVAL",
        "UUID",
        "JSON",
        "JSONB",
        "SMALLINT",
        "INTEGER",
        "BIGINT",
        "REAL",
        "DOUBLE PRECISION",
        "NUMERIC",
        "BOOLEAN",
        "INET",
        "CIDR",
    }
)
# The canonical integer type names, read from the one range table.
_INTEGER_RANGES: frozendict[str, tuple[int, int]] = frozendict(
    {name: INTEGER_COLUMN_RANGES[name] for name in ("SMALLINT", "INTEGER", "BIGINT")}
)
# Every value of the source is a value of the target, exactly.
_WIDENINGS = frozenset(
    {
        ("SMALLINT", "INTEGER"),
        ("SMALLINT", "BIGINT"),
        ("INTEGER", "BIGINT"),
        ("SMALLINT", "NUMERIC"),
        ("INTEGER", "NUMERIC"),
        ("BIGINT", "NUMERIC"),
        ("SMALLINT", "DOUBLE PRECISION"),
        ("INTEGER", "DOUBLE PRECISION"),
        ("REAL", "DOUBLE PRECISION"),
        ("JSON", "JSONB"),
        ("CIDR", "INET"),
    }
)
# A zone-less time given a zone: it was written as UTC, which is how the
# platform has always read a naive time it stored.
_ZONE_ASSIGNMENTS: frozendict[tuple[str, str], str] = frozendict(
    {
        ("TIMESTAMP", "TIMESTAMPTZ"): "{col} AT TIME ZONE 'UTC'",
        ("DATE", "TIMESTAMPTZ"): "{col}::timestamp AT TIME ZONE 'UTC'",
        ("DATE", "TIMESTAMP"): "{col}::timestamp",
    }
)


def _canonical_type(type_sql: str) -> str:
    """A type as one spelling: its equivalence group's name, sizes kept."""
    text = " ".join(type_sql.upper().split())
    for canonical, group in TYPE_EQUIVALENTS.items():
        if text in group:
            return canonical
    if text == "SERIAL":
        return "INTEGER"
    if text == "BIGSERIAL":
        return "BIGINT"
    return text


def _base_type(type_sql: str) -> str:
    return type_sql.split("(", 1)[0].strip()


def _type_length(type_sql: str) -> int | None:
    """The declared length of a ``VARCHAR(n)`` / ``CHAR(n)``, else None."""
    if "(" not in type_sql:
        return None
    inner = type_sql.split("(", 1)[1].rstrip(")").strip()
    return int(inner) if ascii_digits(inner) else None


def _shaped(conversion: TypeConversion, shape: str | None) -> TypeConversion:
    """``conversion`` into JSON, narrowed to rows whose JSON is ``shape``.

    Text that parses as JSON converts, but a column declared as a dict reads
    only objects back and one declared as a list only arrays: a row holding
    ``5`` or ``"x"`` would convert and then fail every read of it. Such rows
    are counted with the ones that do not parse, and refused by name. Text
    that is empty converts to NULL, as every text conversion does.
    """
    if shape is None or _base_type(_canonical_type(conversion.source)) not in (
        _TEXT_TYPES
    ):
        return conversion
    target = _base_type(conversion.target)
    if target not in ("JSON", "JSONB"):
        return conversion
    cast = target.lower()
    literal = render_sql_literal(cast)
    shaped = (
        "(NULLIF({col}, '') IS NULL OR CASE WHEN pg_input_is_valid({col}, "
        f"{literal}) THEN {cast}_typeof({{col}}::{cast}) = '{shape}' ELSE FALSE END)"
    )
    return TypeConversion(
        conversion.source, conversion.target, conversion.using, shaped
    )


def column_conversion(old_type: str, new_type: str) -> TypeConversion | None:
    """The platform's conversion of a column from ``old_type`` to ``new_type``.

    None when there is no conversion the platform stands behind: the pair
    changes what values mean (a float to an integer, a boolean to a date), or
    the types are not ones this table knows. The caller refuses such a change
    by name.

    What converts:

    - a widening — every source value is a target value, exactly;
    - an integer narrowing, for the rows inside the target's range;
    - a zone-less time given a zone, read as UTC;
    - text parsed into a type whose text form round-trips, for the rows that
      parse; an empty string is how a text column says "no value", so it
      becomes NULL (the column's nullability then decides whether NULL is
      allowed);
    - a value rendered as text, and text shortened to a length, for the rows
      that fit.
    """
    old = _canonical_type(old_type)
    new = _canonical_type(new_type)
    old_base, new_base = _base_type(old), _base_type(new)
    if old == new:
        return None
    try:
        target_sql = validate_type(new_type, source="column_conversion").lower()
    except IdentifierError:
        # A type outside the allowlist (an extension's, an enum's) is one this
        # table cannot vouch for a conversion into.
        return None

    if old_base in _TEXT_TYPES and new_base in _TEXT_TYPES:
        length = _type_length(new)
        if length is None:
            return TypeConversion(old, new, "{col}::" + target_sql)
        source_length = _type_length(old)
        fits = (
            "TRUE"
            if source_length is not None and source_length <= length
            else f"char_length({{col}}) <= {length}"
        )
        return TypeConversion(old, new, "{col}::" + target_sql, fits)

    if old_base in _TEXT_TYPES and new_base in _TEXT_ROUND_TRIP:
        literal = render_sql_literal(target_sql)
        return TypeConversion(
            old,
            new,
            "NULLIF({col}, '')::" + target_sql,
            f"NULLIF({{col}}, '') IS NULL OR pg_input_is_valid({{col}}, {literal})",
        )

    if new_base in _TEXT_TYPES and old_base in _TEXT_ROUND_TRIP:
        length = _type_length(new)
        fits = "TRUE" if length is None else f"char_length({{col}}::text) <= {length}"
        return TypeConversion(old, new, "{col}::" + target_sql, fits)

    if "(" not in new and (old_base, new_base) in _WIDENINGS:
        return TypeConversion(old, new, "{col}::" + target_sql)

    if old_base in _INTEGER_RANGES and new_base in _INTEGER_RANGES:
        low, high = _INTEGER_RANGES[new_base]
        return TypeConversion(
            old, new, "{col}::" + target_sql, f"{{col}} BETWEEN {low} AND {high}"
        )

    zoned = _ZONE_ASSIGNMENTS.get((old_base, new_base))
    if zoned is not None:
        return TypeConversion(old, new, zoned)
    return None


def enum_column_conversion(enum_type: str, new_type: str) -> TypeConversion | None:
    """The conversion of a PostgreSQL enum column into the text column a model
    declares, or None for any other target.

    The platform never declares an enum type — an enum field is TEXT held to
    its members by a derived CHECK — so a live enum column is one an older
    release created. Every label of an enum is a text value, so the column
    renders to text exactly; a ``VARCHAR(n)`` target converts the rows whose
    label fits. Which labels the model still has is the CHECK's to decide,
    counted over the converted rows like any CHECK over a converted column:
    a label the enum class no longer has (a removed or renamed member) is a
    refusal naming the rows, never a value dropped.
    """
    new = _canonical_type(new_type)
    new_base = _base_type(new)
    if new_base not in _TEXT_TYPES:
        return None
    try:
        target_sql = validate_type(new_type, source="enum_column_conversion").lower()
    except IdentifierError:
        return None
    length = _type_length(new)
    fits = "TRUE" if length is None else f"char_length({{col}}::text) <= {length}"
    return TypeConversion(enum_type, new, "{col}::text::" + target_sql, fits)


#: A SQL text's single-quoted literals, double-quoted identifiers and bare
#: words, in order: what an identifier rewrite or scan walks, so a literal
#: (``'status'``) is never read as the column of that name.
_SQL_LITERAL_OR_NAME: Final = immortal(
    re.compile(r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|[A-Za-z_][A-Za-z0-9_$]*")
)


def _sql_names(sql: str) -> frozenset[str]:
    """Every identifier a SQL text names outside its string literals."""
    names: set[str] = set()
    for match in _SQL_LITERAL_OR_NAME.finditer(sql):
        token = match.group(0)
        if token.startswith("'"):
            continue
        if token.startswith('"'):
            names.add(token[1:-1].replace('""', '"'))
        else:
            names.add(token.lower())
    return frozenset(names)


def _rename_identifiers(sql: str, mapping: dict[str, str]) -> str:
    """``sql`` with every identifier in ``mapping`` replaced by its new name,
    string literals untouched — a live index's text as PostgreSQL deparses it
    once the columns it reads are renamed."""

    def swap(match: re.Match[str]) -> str:
        token = match.group(0)
        if token.startswith("'"):
            return token
        if token.startswith('"'):
            inner = token[1:-1].replace('""', '"')
            return _qi(mapping[inner]) if inner in mapping else token
        return mapping.get(token.lower(), token)

    return _SQL_LITERAL_OR_NAME.sub(swap, sql)


def index_columns_read(idx: Index, candidates: frozenset[str]) -> frozenset[str]:
    """The columns among ``candidates`` a declared index reads: its key and
    INCLUDE columns, and the names its predicate and expressions mention."""
    read = {name.lstrip("-") for name in idx.fields} | set(idx.include)
    for sql in (idx.where or "", *idx.expressions):
        read |= _sql_names(sql)
    return frozenset(read) & candidates


def _check_renames(table: str, columns: dict[str, ModelColumn]) -> None:
    """Refuse a rename declaration no table can honour: a former name the
    model still declares, or one two fields both claim."""
    claimed: dict[str, str] = {}
    for name, column in columns.items():
        old = column.renamed_from
        if old is None:
            continue
        if old in columns:
            raise ValueError(
                f"{table}.{name}: Field(renamed_from={old!r}) names a column the "
                f"model still declares — a rename leaves one of the two"
            )
        if old in claimed:
            raise ValueError(
                f"{table}: {claimed[old]} and {name} both declare "
                f"renamed_from={old!r} — one column is renamed to one name"
            )
        claimed[old] = name


def declared_renames(
    model: ModelSchema, db_table: DbTable
) -> tuple[ColumnRenameOp, ...]:
    """The renames a model declares that this live table still needs.

    A column whose ``Field(renamed_from=...)`` names a column the table holds,
    while the table lacks the declared name, is renamed in place — the one
    lossless reading of "this column used to be called that". A table holding
    both names keeps both (the former is a column the model does not declare,
    reported and kept); a table holding neither gets the column added.
    ``hyper setup``'s repair and ``makemigrations`` both read renames here.

    A name derived from the old column goes with it, so the renamed table is
    the one a fresh setup builds: the constraint PostgreSQL named after it
    (``<table>_<column>_not_null`` / ``_key`` / ``_fkey``, shortened as
    PostgreSQL shortens them) and the ``index=True`` index
    (``idx_<table>_<column>``) are renamed after the column.
    """
    table = model.table
    columns = tuple(
        RenameColumn(table=table, old_name=column.renamed_from, new_name=name)
        for name, column in model.columns.items()
        if column.renamed_from is not None
        and name not in db_table.columns
        and column.renamed_from in db_table.columns
    )
    if not columns:
        return ()
    mapping = {op.old_name: op.new_name for op in columns}
    followers: list[ColumnRenameOp] = []
    for constraint in db_table.constraints:
        old_key = tuple(constraint.columns)
        if not set(old_key) & mapping.keys():
            continue
        new_key = tuple(mapping.get(name, name) for name in old_key)
        for label in ("not_null", "key", "fkey"):
            if constraint.name == default_constraint_name(table, old_key, label):
                followers.append(
                    RenameConstraint(
                        table=table,
                        name=constraint.name,
                        new_name=default_constraint_name(table, new_key, label),
                    )
                )
                break
    followers.extend(
        RenameIndex(
            table=table,
            name=index.name,
            new_name=f"idx_{table}_{mapping[index.columns[0]]}",
        )
        for index in db_table.indexes
        if len(index.columns) == 1
        and index.columns[0] in mapping
        and index.name == f"idx_{table}_{index.columns[0]}"
    )
    return (*columns, *followers)


def renamed_table(db_table: DbTable, renames: Sequence[ColumnRenameOp]) -> DbTable:
    """``db_table`` as it is once ``renames`` have run.

    Every other comparison is made against this, so a declared rename is one
    statement — not a missing column, an undeclared one, and every index and
    key over it read as drift. Index and constraint texts are rewritten the
    way PostgreSQL deparses them after the rename (identifiers only, never a
    string literal).
    """
    if not renames:
        return db_table
    mapping = {
        op.old_name: op.new_name for op in renames if isinstance(op, RenameColumn)
    }
    constraint_names = {
        op.name: op.new_name for op in renames if isinstance(op, RenameConstraint)
    }
    index_names = {
        op.name: op.new_name for op in renames if isinstance(op, RenameIndex)
    }

    def col(name: str) -> str:
        return mapping.get(name, name)

    def text(sql: str | None) -> str | None:
        return None if sql is None else _rename_identifiers(sql, mapping)

    return replace(
        db_table,
        columns={
            col(name): replace(column, name=col(name))
            for name, column in db_table.columns.items()
        },
        constraints=[
            replace(
                constraint,
                name=constraint_names.get(constraint.name, constraint.name),
                columns=[col(name) for name in constraint.columns],
                definition=text(constraint.definition),
            )
            for constraint in db_table.constraints
        ],
        indexes=[
            replace(
                index,
                name=index_names.get(index.name, index.name),
                columns=[col(name) for name in index.columns],
                definition=text(index.definition),
                predicate=text(index.predicate),
            )
            for index in db_table.indexes
        ],
    )


@dataclass(frozen=True, slots=True)
class RenameCandidates:
    """The shape a rename the model did not declare leaves: columns the table
    holds that the model does not declare (``old``) beside columns the model
    declares that the table lacks (``new``), each in its side's order."""

    old: tuple[str, ...]
    new: tuple[str, ...]


def undeclared_rename_candidates(
    model: ModelSchema, db_table: DbTable
) -> RenameCandidates | None:
    """The undeclared and missing columns of a table, when it has both — else
    None.

    Nothing here can tell a rename (with or without a change of type) from a
    column withdrawn while another is added: the repair refuses every such
    shape by name (:func:`_rename_refusals`) until the model declares
    ``Field(renamed_from=...)`` or the old column is dropped, and
    ``makemigrations`` writes the DROP + ADD the model literally states, the
    drop's warning naming the declaration that would keep the rows. With more
    than one column on either side no pair is guessed.
    """
    missing = tuple(name for name in model.columns if name not in db_table.columns)
    extra = tuple(name for name in db_table.columns if name not in model.columns)
    if not missing or not extra:
        return None
    return RenameCandidates(old=extra, new=missing)


def _declared_type(column: ModelColumn) -> str:
    """The type a model column is created with (an auto key is an INTEGER)."""
    return "INTEGER" if column.is_auto else column.type_sql


def _live_type(column: DbColumn) -> str:
    """A live column's type as a refusal names it (an enum by its own name)."""
    return column.enum_type if column.enum_type is not None else column.type_display


def _rename_refusals(
    model: ModelSchema, db_table: DbTable, candidates: RenameCandidates
) -> list[RepairRefusal]:
    """One refusal per undeclared column of a rename shape, naming the
    missing column(s) it may have become and the two decisions."""
    table = model.table
    if len(candidates.old) == 1 and len(candidates.new) == 1:
        (old,), (new,) = candidates.old, candidates.new
        live, declared = (
            _live_type(db_table.columns[old]),
            _declared_type(model.columns[new]),
        )
        if _types_equivalent(declared, db_table.columns[old].type_display):
            reason = (
                f"is not declared and {new} is missing, of the same type: "
                f"declare the rename (Field(renamed_from={old!r}) on {new}) "
                f"or drop {old}"
            )
        else:
            reason = (
                f"is not declared and {new} is missing, of another type "
                f"({old} is {live}, {new} declared {declared}): declare the "
                f"rename (Field(renamed_from={old!r}) on {new}; the column is "
                f"renamed, then converted) or drop {old}"
            )
        return [RepairRefusal(table, old, reason)]
    missing = ", ".join(candidates.new)
    undeclared = ", ".join(candidates.old)
    return [
        RepairRefusal(
            table,
            old,
            f"is not declared and {missing} "
            f"{'is' if len(candidates.new) == 1 else 'are'} missing, beside "
            f"undeclared {undeclared}: no rename between them is guessed — "
            f"declare each rename (Field(renamed_from={old!r}) on the column it "
            f"became) or drop {old}",
        )
        for old in candidates.old
    ]


def _reads_enum_type(definition: str | None, enum_type: str) -> bool:
    """Whether a live index or constraint text casts to ``enum_type``
    (``'queued'::jorbstate``): PostgreSQL rewrites such a definition with the
    column it reads and refuses it once that column is text."""
    if not definition:
        return False
    bare = enum_type.rsplit(".", 1)[-1].strip('"')
    return (
        re.search(rf'::\s*(?:[\w"]+\.)?"?{re.escape(bare)}"?(?![\w$])', definition)
        is not None
    )


# ─── Database Introspector ─────────────────────────────────────────────────────


#: Every view reading a column of the named tables of one schema — through
#: its rewrite rule's column dependency — and every view over such a view, at
#: its greatest depth, with the table columns under it.
_DEPENDENT_VIEWS_SQL: Final = (
    "WITH RECURSIVE dep AS ("
    " SELECT t.relname AS table_name, a.attname::text AS column_name,"
    " r.ev_class AS view_oid, 1 AS depth"
    " FROM pg_catalog.pg_depend d"
    " JOIN pg_catalog.pg_rewrite r ON r.oid = d.objid"
    " JOIN pg_catalog.pg_class t ON t.oid = d.refobjid"
    " JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace"
    " JOIN pg_catalog.pg_attribute a"
    " ON a.attrelid = t.oid AND a.attnum = d.refobjsubid"
    " WHERE d.classid = 'pg_catalog.pg_rewrite'::regclass"
    " AND d.refclassid = 'pg_catalog.pg_class'::regclass"
    " AND d.refobjsubid > 0 AND r.ev_class <> t.oid"
    " AND n.nspname = $1 AND t.relname = ANY($2::text[])"
    " UNION"
    " SELECT dep.table_name, dep.column_name, r.ev_class, dep.depth + 1"
    " FROM dep"
    " JOIN pg_catalog.pg_depend d ON d.refobjid = dep.view_oid"
    " AND d.classid = 'pg_catalog.pg_rewrite'::regclass"
    " AND d.refclassid = 'pg_catalog.pg_class'::regclass"
    " JOIN pg_catalog.pg_rewrite r ON r.oid = d.objid"
    " WHERE r.ev_class <> dep.view_oid AND dep.depth < 64"
    ") SELECT dep.table_name, v.relname AS view_name, vn.nspname AS view_schema,"
    " v.relkind = 'm' AS materialized,"
    " array_agg(DISTINCT dep.column_name) AS columns, max(dep.depth) AS depth"
    " FROM dep"
    " JOIN pg_catalog.pg_class v ON v.oid = dep.view_oid"
    " JOIN pg_catalog.pg_namespace vn ON vn.oid = v.relnamespace"
    " GROUP BY dep.table_name, v.relname, vn.nspname, v.relkind"
    " ORDER BY dep.table_name, max(dep.depth), v.relname"
)


class DatabaseIntrospector:
    """Introspect PostgreSQL schema from system catalogs via pg.zig."""

    @staticmethod
    async def introspect(
        db,
        schema: str | None = None,
        include_views: bool = False,
        only_tables: frozenset[str] | None = None,
    ) -> SchemaSnapshot:
        """Introspect full database schema, return SchemaSnapshot.

        Args:
            db: Database connection
            schema: PostgreSQL schema name. ``None`` (the default) is the
                connection's ``current_schema()`` — the schema an unqualified
                CREATE TABLE lands in, so the walk reads the tables the
                models' DDL actually made. A fixed ``"public"`` default read
                a different schema from the one written to whenever the
                connection's ``search_path`` put another schema first.
            include_views: If True, also introspect views and materialized views
            only_tables: Restrict the walk to these table names, so a caller
                that already knows which tables it cares about — a repair, a
                drift probe — does not read the rest. A name not present in
                the database simply does not appear in the returned snapshot,
                exactly as in a full walk.

        The walk is a fixed number of catalog queries however many tables it
        reads: the table listing, then columns, constraints, the columns of
        the tables foreign keys reference, indexes and triggers, each asked
        once for every table at once. Asking them table by table made a
        startup that checks thirty tables pay a hundred and fifty round trips,
        and on a busy host every one of them waits to be scheduled twice.
        """
        tables: dict[str, DbTable] = {}
        if schema is None:
            schema = await db.query_val("SELECT current_schema()")

        # 1. Get all tables (and optionally views)
        relkinds = "'r'"  # ordinary tables
        if include_views:
            relkinds = "'r', 'v', 'm'"  # + views + materialized views
        table_rows = await db.query(
            "SELECT c.relname, c.reloptions, "
            "pg_catalog.obj_description(c.oid, 'pg_class') AS table_comment "
            "FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            f"WHERE c.relkind IN ({relkinds}) AND n.nspname = $1 "
            "AND c.relname NOT LIKE 'pg_%' "
            "ORDER BY c.relname",
            schema,
        )

        listed = [
            row
            for row in table_rows
            if only_tables is None or row["relname"] in only_tables
        ]
        names = [row["relname"] for row in listed]
        for row in listed:
            tables[row["relname"]] = DbTable(
                name=row["relname"],
                reloptions=tuple(row["reloptions"] or ()),
                comment=row["table_comment"],
                schema=schema,
            )
        if not names:
            snapshot = SchemaSnapshot(tables=tables, timestamp=utc_now().isoformat())
            snapshot.compute_checksum()
            return snapshot

        # 2. Columns of every table, and each table's attnum→name map for the
        # constraint resolution below.
        attnum_maps: dict[str, dict[int, str]] = {name: {} for name in names}
        col_rows = await db.query(
            "SELECT c.relname AS table_name, a.attname, t.typname, a.attnotnull, "
            "a.atthasdef, pg_catalog.pg_get_expr(d.adbin, d.adrelid) AS default_expr, "
            "a.attnum, a.atttypmod, "
            "pg_catalog.col_description(a.attrelid, a.attnum) AS col_comment, "
            "CASE WHEN t.typtype = 'e' "
            "THEN pg_catalog.format_type(a.atttypid, NULL) END AS enum_type, "
            "CASE WHEN t.typname = 'varchar' OR t.typname = 'bpchar' "
            "THEN CASE WHEN a.atttypmod > 0 THEN a.atttypmod - 4 ELSE NULL END "
            "ELSE NULL END AS char_max_length "
            "FROM pg_catalog.pg_attribute a "
            "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "JOIN pg_catalog.pg_type t ON a.atttypid = t.oid "
            "LEFT JOIN pg_catalog.pg_attrdef d "
            "ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
            "WHERE n.nspname = $1 AND c.relname = ANY($2::text[]) "
            "AND a.attnum > 0 AND NOT a.attisdropped "
            "ORDER BY c.relname, a.attnum",
            schema,
            names,
        )
        for crow in col_rows:
            attnum_maps[crow["table_name"]][crow["attnum"]] = crow["attname"]
            default_expr = crow.get("default_expr")
            is_serial = bool(
                default_expr
                and isinstance(default_expr, str)
                and default_expr.startswith("nextval(")
            )
            char_max_length = crow.get("char_max_length")
            type_display = _normalize_pg_type(
                crow["typname"], char_max_length, crow.get("atttypmod")
            )
            tables[crow["table_name"]].columns[crow["attname"]] = DbColumn(
                name=crow["attname"],
                type_name=crow["typname"],
                type_display=type_display,
                nullable=not crow["attnotnull"],
                has_default=crow["atthasdef"],
                default_expr=default_expr,
                is_serial=is_serial,
                char_max_length=char_max_length,
                comment=crow["col_comment"],
                enum_type=crow["enum_type"],
            )

        # 3. Constraints of every table, local columns resolved through the
        # attnum maps; the columns of every table a foreign key references
        # are read once, together.
        con_rows = await db.query(
            "SELECT rel.relname AS table_name, con.conname, con.contype, "
            "con.conkey, con.confkey, con.confdeltype, con.confdelsetcols, "
            "con.convalidated, "
            "frel.relname AS fk_table, "
            "CASE WHEN con.contype IN ('c', 'x') "
            "THEN pg_catalog.pg_get_constraintdef(con.oid) END AS definition, "
            "NOT COALESCE(con.contype = 'u' AND ix.indnullsnotdistinct, FALSE) "
            "AS nulls_distinct "
            "FROM pg_catalog.pg_constraint con "
            "JOIN pg_catalog.pg_class rel ON rel.oid = con.conrelid "
            "JOIN pg_catalog.pg_namespace nsp ON nsp.oid = rel.relnamespace "
            "LEFT JOIN pg_catalog.pg_class frel ON frel.oid = con.confrelid "
            "LEFT JOIN pg_catalog.pg_index ix ON ix.indexrelid = con.conindid "
            "WHERE nsp.nspname = $1 AND rel.relname = ANY($2::text[]) "
            "ORDER BY rel.relname, con.oid",
            schema,
            names,
        )
        fk_targets = sorted(
            {
                crow["fk_table"]
                for crow in con_rows
                if crow.get("fk_table") and crow.get("confkey")
            }
        )
        fk_attnum_maps: dict[str, dict[int, str]] = {}
        if fk_targets:
            fk_col_rows = await db.query(
                "SELECT c.relname AS table_name, a.attnum, a.attname "
                "FROM pg_catalog.pg_attribute a "
                "JOIN pg_catalog.pg_class c ON c.oid = a.attrelid "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = $1 AND c.relname = ANY($2::text[]) "
                "AND a.attnum > 0 AND NOT a.attisdropped",
                schema,
                fk_targets,
            )
            for frow in fk_col_rows:
                fk_attnum_maps.setdefault(frow["table_name"], {})[frow["attnum"]] = (
                    frow["attname"]
                )

        for crow in con_rows:
            attnum_map = attnum_maps[crow["table_name"]]
            conkey = crow.get("conkey") or []
            confkey = crow.get("confkey") or []
            col_names = [
                attnum_map[a]
                for a in (conkey if isinstance(conkey, list) else [])
                if a in attnum_map
            ]
            fk_col_names = []
            fk_table = crow.get("fk_table")
            if fk_table and confkey:
                fk_map = fk_attnum_maps.get(fk_table, {})
                fk_col_names = [
                    fk_map[a]
                    for a in (confkey if isinstance(confkey, list) else [])
                    if a in fk_map
                ]
            confdeltype = crow.get("confdeltype")
            fk_on_delete = (
                _CONFDELTYPE_TO_ACTION.get(confdeltype)
                if crow["contype"] == "f"
                else None
            )
            set_cols = crow.get("confdelsetcols")
            fk_set_columns = (
                [attnum_map[a] for a in set_cols if a in attnum_map]
                if isinstance(set_cols, list) and set_cols
                else None
            )
            tables[crow["table_name"]].constraints.append(
                DbConstraint(
                    name=crow["conname"],
                    type=crow["contype"],
                    columns=col_names,
                    fk_table=fk_table,
                    fk_columns=fk_col_names or None,
                    fk_on_delete=fk_on_delete,
                    fk_set_columns=fk_set_columns,
                    definition=crow.get("definition"),
                    validated=bool(crow["convalidated"]),
                    nulls_distinct=bool(crow["nulls_distinct"]),
                )
            )

        # 4. Non-constraint indexes of every table. Resolve the column names
        # inside SQL via a text[] ARRAY subquery. `pg_index.indkey` is an
        # ``int2vector`` (not a real array): the pg.zig decoder surfaces it as
        # an empty STRING, so resolving it in Python yields no columns and
        # every secondary index diffs as "missing" forever (non-idempotent).
        # The ARRAY(... unnest(indkey) ...) approach returns a proper text[]
        # the decoder handles, and preserves column order via WITH ORDINALITY.
        # Expression-index positions (attnum 0) simply don't join and are
        # dropped, which is fine — Meta.indexes are matched by name.
        idx_rows = await db.query(
            "SELECT t.relname AS table_name, i.relname AS index_name, "
            "ix.indisunique, "
            "am.amname AS method, ix.indnkeyatts AS key_count, "
            "ix.indoption::text AS options, "
            "pg_catalog.pg_get_expr(ix.indpred, ix.indrelid) AS predicate, "
            "ix.indexprs IS NOT NULL AS has_expressions, "
            "pg_catalog.pg_get_indexdef(ix.indexrelid) AS definition, "
            "ARRAY( "
            "  SELECT a.attname "
            "  FROM unnest(string_to_array(ix.indkey::text, ' ')::int[]) "
            "       WITH ORDINALITY AS k(attnum, ord) "
            "  JOIN pg_catalog.pg_attribute a "
            "    ON a.attrelid = ix.indrelid AND a.attnum = k.attnum "
            "  ORDER BY k.ord "
            ") AS col_names "
            "FROM pg_catalog.pg_index ix "
            "JOIN pg_catalog.pg_class i ON i.oid = ix.indexrelid "
            "JOIN pg_catalog.pg_am am ON am.oid = i.relam "
            "JOIN pg_catalog.pg_class t ON t.oid = ix.indrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = t.relnamespace "
            "WHERE n.nspname = $1 AND t.relname = ANY($2::text[]) "
            "AND NOT ix.indisprimary "
            "AND NOT EXISTS ( "
            "  SELECT 1 FROM pg_catalog.pg_constraint c "
            "  WHERE c.conindid = ix.indexrelid "
            ") "
            "ORDER BY t.relname, ix.indexrelid",
            schema,
            names,
        )
        for irow in idx_rows:
            idx_col_names = irow.get("col_names") or []
            # ``indoption`` is an int2vector, which reaches Python as its
            # text form ("0 3"); split it here rather than asking the
            # decoder for a type it does not have.
            options_text = irow["options"] or ""
            tables[irow["table_name"]].indexes.append(
                DbIndex(
                    name=irow["index_name"],
                    columns=list(idx_col_names),
                    unique=irow["indisunique"],
                    definition=irow["definition"],
                    method=irow["method"],
                    key_count=int(irow["key_count"]),
                    options=tuple(int(part) for part in options_text.split()),
                    predicate=irow["predicate"],
                    has_expressions=bool(irow["has_expressions"]),
                )
            )

        # 5. User-defined triggers (not the internal ones a FK installs), by
        # name — how a hierarchy guard and a Meta-declared row trigger are
        # matched against their model.
        trigger_rows = await db.query(
            "SELECT c.relname AS table_name, t.tgname FROM pg_catalog.pg_trigger t "
            "JOIN pg_catalog.pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = $1 AND c.relname = ANY($2::text[]) "
            "AND NOT t.tgisinternal "
            "ORDER BY c.relname, t.tgname",
            schema,
            names,
        )
        for trigger_row in trigger_rows:
            tables[trigger_row["table_name"]].triggers.append(trigger_row["tgname"])

        # 6. The views reading each table's columns, directly or through other
        # views: PostgreSQL changes no type of a column a view reads, so a
        # conversion drops and recreates the declared ones and refuses over
        # any other (``_view_dependents``).
        view_rows = await db.query(_DEPENDENT_VIEWS_SQL, schema, names)
        for view_row in view_rows:
            tables[view_row["table_name"]].dependent_views.append(
                DbDependentView(
                    name=view_row["view_name"],
                    schema=view_row["view_schema"],
                    materialized=bool(view_row["materialized"]),
                    columns=tuple(sorted(view_row["columns"] or ())),
                    depth=int(view_row["depth"]),
                )
            )

        snapshot = SchemaSnapshot(
            tables=tables,
            timestamp=utc_now().isoformat(),
        )
        snapshot.compute_checksum()
        return snapshot


# ─── Model Schema Extractor ───────────────────────────────────────────────────

#: The JSON type a JSON column's every value is, by its annotation's base type.
_JSON_SHAPES: frozendict[str, str] = frozendict(
    {
        "dict": "object",
        "list": "array",
        "tuple": "array",
        "set": "array",
        "frozenset": "array",
    }
)


def _json_shape(model_class: type, field_name: str) -> str | None:
    """``"object"``/``"array"`` for a JSON column annotated as a container."""
    if _field_to_sql_type(model_class, field_name).upper() not in ("JSON", "JSONB"):
        return None
    annotation = declared_annotations(model_class).get(field_name)
    if annotation is None:
        return None
    return _JSON_SHAPES.get(_annotation_pg_key(annotation))


class ModelExtractor:
    """Extract schema from Model class definitions.

    Every column attribute this produces — SQL type, nullability, DEFAULT — is
    asked of the same functions ``generate_ddl_for_model`` asks, rather than
    re-derived here from the class body. That is the whole point of the class:
    the table a model's columns are compared against is the table
    ``generate_ddl_for_model`` created, so any question this module answers
    differently is drift that never converges. A second derivation reading the
    same declarations cannot stay in step with the first — each time one of them
    learns a new shape of declaration, the other keeps emitting an ``ALTER
    COLUMN`` for a column that was never going to change.
    """

    @staticmethod
    def extract(model_class) -> ModelSchema:
        """Extract ModelSchema from a Model class with _meta."""
        meta = model_class._meta
        columns = {}

        for field_name, field_meta in meta.fields.items():
            columns[field_name] = ModelColumn(
                name=field_name,
                type_sql=ModelExtractor._get_type(model_class, field_name, field_meta),
                nullable=ModelExtractor._is_nullable(
                    model_class, field_name, field_meta
                ),
                is_pk=field_meta.primary_key,
                is_auto=field_meta.auto,
                is_unique=field_meta.unique,
                has_index=field_meta.index,
                default_sql=ModelExtractor._get_default_sql(
                    model_class,
                    field_name,
                    ModelExtractor._get_type(model_class, field_name, field_meta),
                ),
                foreign_key=field_meta.foreign_key,
                on_delete=field_meta.on_delete,
                json_shape=_json_shape(model_class, field_name),
                fk_scope=(
                    foreign_key_scope(model_class, field_name)
                    if field_meta.foreign_key
                    else None
                ),
                renamed_from=field_meta.renamed_from,
            )

        # STI: a child's own columns live on the PARENT's shared table, and
        # generate_ddl_for_model creates them there. Without them here the
        # parent's schema is the table minus every child-specific column, and a
        # diff against the live table reads each one as a column the models no
        # longer declare — a DROP COLUMN for data a child model is actively
        # using. They are nullable and carry no constraints, exactly as that
        # generator emits them, because a row of one child type has no value
        # for another child's column.
        for field_name, (child_cls, child_meta) in meta.sti_child_fields.items():
            columns[field_name] = ModelColumn(
                name=field_name,
                type_sql=ModelExtractor._get_type(child_cls, field_name, child_meta),
                nullable=True,
                is_pk=False,
                is_auto=False,
                is_unique=False,
                has_index=False,
                default_sql=ModelExtractor._get_default_sql(
                    child_cls,
                    field_name,
                    ModelExtractor._get_type(child_cls, field_name, child_meta),
                ),
                foreign_key=None,
                on_delete=None,
                renamed_from=child_meta.renamed_from,
            )
        _check_renames(meta.table, columns)

        # Detect M2M fields
        m2m_tables = []
        for attr_name in dir(model_class):
            attr = model_class.__dict__.get(attr_name)
            if isinstance(attr, ManyToManyField) and attr._junction_table:
                m2m_tables.append(
                    {
                        "junction_table": attr._junction_table,
                        "source_col": attr._source_col,
                        "target_col": attr._target_col,
                        "source_table": attr._source_table,
                        "target_table": attr._target_table_name,
                    }
                )

        # Meta.unique_together / Meta.indexes — composite constraints and
        # indexes live on TableMeta, not on any single field. Without carrying
        # them here they are never generated or diffed (silent schema loss).
        unique_together = [tuple(ut) for ut in meta.unique_together]
        meta_indexes = list(meta.indexes)

        return ModelSchema(
            table=meta.table,
            columns=columns,
            m2m_tables=m2m_tables,
            _model=model_class,
            unique_together=unique_together,
            nulls_not_distinct=meta.nulls_not_distinct,
            meta_indexes=meta_indexes,
            checks=list(model_check_constraints(model_class)),
            acyclic_guard=acyclic_guard(model_class),
            triggers=model_triggers(model_class),
            unlogged=meta.unlogged,
            storage=meta.storage,
            comments=model_comments(model_class),
            views=meta.views,
        )

    @staticmethod
    def _get_type(model_class, field_name, field_meta) -> str:
        """The column's SQL type, decided where the CREATE TABLE decides it.

        Three shapes, each delegated to the function ``generate_ddl_for_model``
        calls for it:

        - A foreign key takes the TARGET model's primary-key type, not its own
          ``int`` annotation, so a FK to a TEXT/UUID/BIGINT key gets a column
          that can hold one.
        - An identity primary key is reported as the underlying integer type
          (INTEGER / BIGINT) rather than SERIAL / BIGSERIAL, because
          ``ModelColumn`` carries the identity separately in ``is_auto`` and
          ``CreateTable`` renders the sequence from it; introspection reports
          the integer type too, so a comparison against a live table is like
          for like.
        - Everything else is ``_field_to_sql_type``, which is where an explicit
          ``db_type``, a vector's dimensions, a registered custom field's own
          column type, a PEP 563 string annotation and a Decimal's precision are
          each resolved — once, for both generators.

        Nothing is re-derived from the class body here. The version that did
        raised ``AttributeError`` on a plainly-defaulted column (``label: str =
        "unset"`` is a string, not a ``FieldInfo``, and was asked for
        ``vector_dimensions``), read a string annotation as TEXT, ignored a
        custom field's column type, and turned a ``max_length`` validation
        constraint into a ``VARCHAR(n)`` the table was never created with.
        """
        declaration = _declared_column(model_class, field_name)
        if field_meta.foreign_key:
            return _fk_column_sql_type(field_meta.foreign_key, declaration)
        if field_meta.primary_key and field_meta.auto:
            identity = _auto_pk_sql_type(declaration)
            if identity == "SERIAL":
                return "INTEGER"
            if identity == "BIGSERIAL":
                return "BIGINT"
            return identity
        return _field_to_sql_type(model_class, field_name)

    @staticmethod
    def _is_nullable(model_class, field_name, field_meta) -> bool:
        """Whether the column omits NOT NULL, decided as the CREATE TABLE does.

        Two things make a column nullable: an annotation that admits None, and
        an explicit ``Field(default=None)`` on a column whose annotation does
        not. ``_annotation_is_nullable`` answers the first for every shape of
        annotation including the PEP 563 strings a module with
        ``from __future__ import annotations`` produces; the second mirrors the
        suppression ``generate_ddl_for_model`` applies, without which this
        module emits ``SET NOT NULL`` against a column that never had it.

        A primary key and an identity column are neither asked nor rendered
        with nullability — both generators leave that to PRIMARY KEY and to the
        sequence — so the default rule does not apply to them.
        """
        declaration = _declared_column(model_class, field_name)
        if (
            isinstance(declaration, FieldInfo)
            and declaration.default is None
            and not field_meta.primary_key
            and not field_meta.auto
        ):
            return True
        return _annotation_is_nullable(
            declared_annotations(model_class).get(field_name)
        )

    @staticmethod
    def _get_default_sql(model_class, field_name, type_sql: str) -> str | None:
        """The column's DEFAULT clause, produced by the CREATE TABLE's own rule.

        ``_column_default_sql`` is that rule: a database-side
        ``Field(db_default=...)`` wins, then a Python literal default, and a
        BARE declaration (``count: int = 0``, ``state: State = State.DRAFT``)
        is itself the default. It is also where an enum default becomes its
        VALUE — ``'draft'``, the string the column actually stores — rather than
        ``str()`` of the member, which is how this module used to emit
        ``DEFAULT 'ContentState.DRAFT'`` for a column whose table was created
        with ``DEFAULT 'draft'``: a permanent diff, and an ``ALTER COLUMN SET
        DEFAULT`` that would have written a value the enum cannot parse into
        every row inserted without one.
        """
        return _column_default_sql(_declared_column(model_class, field_name), type_sql)

    @staticmethod
    def extract_all() -> list[ModelSchema]:
        """One schema per TABLE, from the model that owns the table.

        The registry holds an entry per model class, and a proxy or an STI child
        shares its parent's table rather than declaring one: several classes,
        one table. Keying the diff by table name — which is what the differ does
        — therefore used to keep whichever of them was registered LAST, so the
        schema a table was compared against depended on class-definition order,
        and for STI it was the last child's view of the table: parent columns
        plus that child's, missing every sibling's. The owner is the model whose
        parents do not already hold this table, and it is the one asked, because
        its schema is the whole table (``extract`` adds the STI children's
        columns to it). A table whose owner is not registered — a proxy imported
        without its parent — still contributes the only schema there is for it.
        """
        return [
            ModelExtractor.extract(model_class)
            for model_class in ModelExtractor.table_owners()
        ]

    @staticmethod
    def table_owners() -> list[type]:
        """The registered model that owns each table — see :meth:`extract_all`."""
        by_table: dict[str, type] = {}
        for model_class in _model_registry.values():
            meta = model_class._meta
            if meta.table in by_table and any(
                parent._meta.table == meta.table for parent in meta.parents
            ):
                continue
            by_table[meta.table] = model_class
        return list(by_table.values())


# ─── Additive repair ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class IndexProbe:
    """A declared index whose live namesake only PostgreSQL can compare.

    A predicate or an expression is text the model states one way and the
    catalog deparses another (``superseded_at IS NULL`` against
    ``(superseded_at IS NULL)``); the one exact comparison is to have
    PostgreSQL deparse the declaration too, on an empty copy of the table.
    """

    name: str
    index: Index
    live: DbIndex


@dataclass(frozen=True, slots=True)
class AdditiveOps:
    """The subset of a model/table diff that only ever adds."""

    columns: tuple[AddColumn, ...] = ()
    indexes: tuple[Operation, ...] = ()
    checks: tuple[AddCheckConstraint, ...] = ()
    # Derived enum CHECKs on the table that no longer describe the model — the
    # enum's members changed. Dropping a CHECK only ever admits more rows, so
    # it cannot invalidate one; leaving it would refuse every write of a value
    # the enum now has.
    stale_checks: tuple[DropConstraint, ...] = ()
    # Derived ledger exclusions on the table that no longer describe the
    # model — its key changed. Unlike a CHECK, the exclusion is what keeps a
    # key's lifetimes apart, so the old one comes off only once every
    # exclusion the model declares is on: a replacement refused over rows
    # that violate it leaves the old one standing, never neither.
    stale_excludes: tuple[DropConstraint, ...] = ()
    # The hierarchy guard the model declares and the table lacks, and guards on
    # the table the model no longer declares in that form. Installing a guard
    # changes no row; a stale one is dropped only after its replacement is in.
    guards: tuple[AddAcyclicGuard, ...] = ()
    stale_guards: tuple[DropAcyclicGuard, ...] = ()
    # The row triggers the model's Meta declares and the table lacks, and the
    # framework triggers on the table it no longer declares in that form.
    triggers: tuple[AddTableTrigger, ...] = ()
    stale_triggers: tuple[DropTableTrigger, ...] = ()
    # Declared indexes present by name whose live definition is not the
    # model's, and those whose comparison needs PostgreSQL's own deparse of
    # the declaration (a predicate, an expression, an operator class).
    rebuild_indexes: tuple[RebuildIndex, ...] = ()
    index_probes: tuple[IndexProbe, ...] = ()
    # Per-field indexes the framework created for ``index=True`` on a column
    # whose model no longer declares it. Dropping an index never invalidates a
    # row; keeping it costs a write on every insert and update.
    stale_indexes: tuple[DropIndex, ...] = ()
    # The table's storage parameters, when its Meta.storage is not what it
    # holds. Setting one rewrites no row.
    storage: AlterTableStorage | None = None
    # The comments the model declares that the table does not hold.
    comments: SetComments | None = None

    @property
    def is_empty(self) -> bool:
        return (
            self.storage is None
            and self.comments is None
            and not self.columns
            and not self.indexes
            and not self.checks
            and not self.stale_checks
            and not self.stale_excludes
            and not self.guards
            and not self.stale_guards
            and not self.triggers
            and not self.stale_triggers
            and not self.rebuild_indexes
            and not self.index_probes
            and not self.stale_indexes
        )


@dataclass(frozen=True, slots=True)
class _TableView:
    """One live table as a repair plans against it.

    ``table`` is the introspected table with the model's declared
    ``renames`` already applied (``renamed_table``); ``additive`` its additive
    diff, whose ``index_probes`` read only columns already there in their
    declared type; ``deferred_probes`` the declared indexes over columns this
    repair adds or converts, settled once it knows which it will.
    """

    table: DbTable
    renames: tuple[ColumnRenameOp, ...]
    additive: AdditiveOps
    deferred_probes: tuple[IndexProbe, ...]


@dataclass(frozen=True, slots=True)
class ColumnChange:
    """One column both the model and the table have, and how they disagree.

    ``new_type`` is the model's type when the types differ, ``nullable`` the
    model's nullability when that differs, and ``default_differs`` whether the
    DEFAULT does; each is None/False when that part agrees.
    """

    column: str
    model: ModelColumn
    live: DbColumn
    new_type: str | None
    nullable: bool | None
    default_differs: bool


@dataclass(frozen=True, slots=True)
class RepairRefusal:
    """A difference between a table and its model the repair will not resolve.

    Each is a decision only an operator can make — rows that do not convert,
    rows a new constraint would refuse, a conversion the platform does not
    stand behind — and is named with the table, the column or constraint it is
    about, and, when rows are the reason, how many.
    """

    table: str
    subject: str
    reason: str
    rows: int = 0
    # Up to REFUSAL_EXAMPLE_ROWS of the offending rows, each named by its
    # primary key — ``(3)``, ``(7, 2)`` — so an operator can find them.
    examples: tuple[str, ...] = ()

    def __str__(self) -> str:
        counted = f" ({self.rows} row(s))" if self.rows else ""
        named = f", e.g. {', '.join(self.examples)}" if self.examples else ""
        return f"{self.table}.{self.subject}: {self.reason}{counted}{named}"


# The operations a repair makes to an existing column, all run in one
# transaction: its type, its nullability, its DEFAULT.
type ColumnAlteration = AlterColumnType | AlterColumnNullable | AlterColumnDefault


@dataclass(frozen=True, slots=True)
class ColumnRowCheck:
    """A condition the rows of a table must meet for a column change to apply.

    The plan counts the rows matching ``where_sql`` and applies the change
    only when there are none; a write between the plan and the apply can add
    one. ``apply`` therefore counts again under the ACCESS EXCLUSIVE lock the
    change takes anyway, when no write can land before the ALTER, and turns
    rows found then into the same refusal the plan would have made — rather
    than letting PostgreSQL refuse the ALTER with a message that names no row
    and abandons the rest of the repair.

    ``whole_column`` is True for a type conversion: rows that do not convert
    leave every change to that column unmade, as the plan does. For a NOT NULL
    tightening only the tightening is withheld.
    """

    column: str
    where_sql: str
    reason: str
    whole_column: bool


class SchemaRepairRefused(RuntimeError):
    """A table differs from its model in a way the repair will not change.

    Raised by :meth:`SchemaRepairer.repair_all` after everything else it could
    do has been done, so a startup that provisions its tables through it stops
    here — naming every refusal — rather than serving from a table that is not
    the one its model describes.
    """

    def __init__(self, refusals: tuple[RepairRefusal, ...]) -> None:
        self.refusals = refusals
        lines = "\n".join(f"  {refusal}" for refusal in refusals)
        super().__init__(
            f"schema repair refused {len(refusals)} change(s) an operator must "
            f"decide:\n{lines}"
        )


class MigrationRefused(RuntimeError):
    """``makemigrations`` met a difference no generated migration can make.

    Each is one the schema repair refuses by name too — an undeclared index
    that reads an enum column through its type, an undeclared view over a
    column whose type changes — and is raised before any file is written,
    so a migration that PostgreSQL would refuse part-way is never produced.
    """

    def __init__(self, refusals: tuple[RepairRefusal, ...]) -> None:
        self.refusals = refusals
        lines = "\n".join(f"  {refusal}" for refusal in refusals)
        super().__init__(
            f"makemigrations refused {len(refusals)} change(s) an operator must "
            f"decide:\n{lines}"
        )


@dataclass(frozen=True, slots=True)
class TableRepairPlan:
    """How one live table differs from its model, and what the repair will do.

    ``exists`` is False when the table is not in the database at all — the
    caller's job then is to CREATE it, which is not a repair.

    Every difference lands in exactly one place: an operation the repair
    applies, a :class:`RepairRefusal` (the repair will not decide it — rows
    that do not convert or would violate the change, a conversion the platform
    has no rule for, a NOT NULL column with no value to give the rows already
    there), or, for the two things a table may hold beyond its model without
    breaking any write the model makes — a column it does not declare that
    accepts a missing value, a UNIQUE constraint the framework did not name —
    a line in ``undeclared_columns`` / ``undeclared_uniques`` that the doctor
    reports and nothing drops.
    """

    table: str
    exists: bool
    # The renames the model declares (``Field(renamed_from=...)``), run before
    # anything else; every other part of the plan reads the table as renamed.
    rename_columns: tuple[ColumnRenameOp, ...] = ()
    add_columns: tuple[AddColumn, ...] = ()
    add_indexes: tuple[Operation, ...] = ()
    add_checks: tuple[AddCheckConstraint, ...] = ()
    drop_stale_checks: tuple[DropConstraint, ...] = ()
    drop_stale_excludes: tuple[DropConstraint, ...] = ()
    add_guards: tuple[AddAcyclicGuard, ...] = ()
    drop_stale_guards: tuple[DropAcyclicGuard, ...] = ()
    add_triggers: tuple[AddTableTrigger, ...] = ()
    drop_stale_triggers: tuple[DropTableTrigger, ...] = ()
    rebuild_indexes: tuple[RebuildIndex, ...] = ()
    drop_stale_indexes: tuple[DropIndex, ...] = ()
    # Type, nullability and DEFAULT changes, in execution order, all run in
    # one transaction.
    alter_columns: tuple[ColumnAlteration, ...] = ()
    # What the rows must still satisfy when ``alter_columns`` runs, counted
    # again under the table's lock (see ColumnRowCheck).
    column_row_checks: tuple[ColumnRowCheck, ...] = ()
    # Declared indexes whose live definition reads a converted enum column
    # through its type (``'queued'::jorbstate``), dropped in the conversion's
    # transaction before the ALTER — PostgreSQL would refuse to carry them
    # across — and created again as declared by ``rebuild_indexes``.
    drop_before_conversion: tuple[DropIndex, ...] = ()
    # Declared views reading a column ``alter_columns`` converts: dropped in
    # the conversion's transaction before the ALTERs (deepest first) and
    # created again as declared after them (shallowest first).
    cycle_views: tuple[CycledView, ...] = ()
    add_uniques: tuple[AddUniqueConstraint, ...] = ()
    drop_stale_uniques: tuple[DropConstraint, ...] = ()
    # Foreign keys under a name the framework no longer gives, renamed to the
    # one it does, before any other foreign-key operation names them.
    rename_constraints: tuple[RenameConstraint, ...] = ()
    add_foreign_keys: tuple[AddForeignKey, ...] = ()
    validate_constraints: tuple[ValidateConstraint, ...] = ()
    # The table's storage parameters brought to its Meta.storage.
    set_storage: AlterTableStorage | None = None
    # The comments brought to the model's Meta.comment / Field(description=).
    set_comments: SetComments | None = None
    refusals: tuple[RepairRefusal, ...] = ()
    undeclared_columns: tuple[str, ...] = ()
    undeclared_uniques: tuple[str, ...] = ()
    # How a refusal names one of this table's rows (its primary key).
    row_label_sql: str = "ctid::text"

    @property
    def guard_names(self) -> tuple[str, ...]:
        return tuple(op.guard.name for op in self.add_guards)

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(op.column for op in self.add_columns)

    @property
    def index_descriptions(self) -> tuple[str, ...]:
        return tuple(op.description() for op in self.add_indexes)

    @property
    def check_names(self) -> tuple[str, ...]:
        return tuple(op.check.name for op in self.add_checks)

    @property
    def has_drift(self) -> bool:
        """True when the repair would change the table or refuse to."""
        return bool(
            self.rename_columns
            or self.add_columns
            or self.add_indexes
            or self.add_checks
            or self.drop_stale_checks
            or self.drop_stale_excludes
            or self.add_guards
            or self.drop_stale_guards
            or self.add_triggers
            or self.drop_stale_triggers
            or self.rebuild_indexes
            or self.drop_stale_indexes
            or self.alter_columns
            or self.add_uniques
            or self.drop_stale_uniques
            or self.rename_constraints
            or self.add_foreign_keys
            or self.validate_constraints
            or self.set_storage is not None
            or self.set_comments is not None
            or self.refusals
        )

    @property
    def has_findings(self) -> bool:
        """True when there is anything at all to report about the table."""
        return self.has_drift or bool(
            self.undeclared_columns or self.undeclared_uniques
        )

    def describe(self) -> list[str]:
        """Every change and refusal, one phrase each — what the doctor prints."""
        parts: list[str] = [op.description() for op in self.rename_columns]
        if self.add_columns:
            parts.append("missing columns " + ", ".join(self.column_names))
        parts.extend(op.description() for op in self.alter_columns)
        parts.extend(
            f"recreate view {cycled.view.name} around the conversion"
            for cycled in self.cycle_views
        )
        if self.add_indexes:
            parts.append("missing " + ", ".join(self.index_descriptions))
        parts.extend(op.description() for op in self.rebuild_indexes)
        parts.extend(op.description() for op in self.drop_stale_indexes)
        parts.extend(op.description() for op in self.add_uniques)
        parts.extend(f"withdrawn unique {op.name}" for op in self.drop_stale_uniques)
        parts.extend(op.description() for op in self.rename_constraints)
        parts.extend(op.description() for op in self.add_foreign_keys)
        parts.extend(op.description() for op in self.validate_constraints)
        if self.add_checks:
            parts.append("missing CHECK constraints " + ", ".join(self.check_names))
        if self.drop_stale_checks:
            parts.append(
                "stale enum CHECK constraints "
                + ", ".join(op.name for op in self.drop_stale_checks)
            )
        if self.drop_stale_excludes:
            parts.append(
                "replaced ledger exclusions "
                + ", ".join(op.name for op in self.drop_stale_excludes)
            )
        if self.add_guards:
            parts.append("missing hierarchy guard " + ", ".join(self.guard_names))
        if self.drop_stale_guards:
            parts.append(
                "stale hierarchy guards "
                + ", ".join(op.name for op in self.drop_stale_guards)
            )
        parts.extend(op.description() for op in self.add_triggers)
        parts.extend(op.description() for op in self.drop_stale_triggers)
        if self.set_storage is not None:
            parts.append(self.set_storage.description())
        if self.set_comments is not None:
            parts.append(self.set_comments.description())
        parts.extend(f"REFUSED {refusal}" for refusal in self.refusals)
        if self.undeclared_columns:
            parts.append(
                "columns the model does not declare (kept) "
                + ", ".join(self.undeclared_columns)
            )
        if self.undeclared_uniques:
            parts.append(
                "unique constraints the model does not declare (kept) "
                + ", ".join(self.undeclared_uniques)
            )
        return parts


@dataclass(frozen=True, slots=True)
class TableRepair:
    """What a repair actually did to one table, and what it refused."""

    table: str
    renamed_columns: tuple[str, ...] = ()
    added_columns: tuple[str, ...] = ()
    added_indexes: tuple[str, ...] = ()
    added_checks: tuple[str, ...] = ()
    dropped_checks: tuple[str, ...] = ()
    added_guards: tuple[str, ...] = ()
    dropped_guards: tuple[str, ...] = ()
    added_triggers: tuple[str, ...] = ()
    dropped_triggers: tuple[str, ...] = ()
    rebuilt_indexes: tuple[str, ...] = ()
    dropped_indexes: tuple[str, ...] = ()
    altered_columns: tuple[str, ...] = ()
    # Declared views dropped and created again around a conversion.
    recreated_views: tuple[str, ...] = ()
    added_uniques: tuple[str, ...] = ()
    dropped_uniques: tuple[str, ...] = ()
    renamed_constraints: tuple[str, ...] = ()
    added_foreign_keys: tuple[str, ...] = ()
    validated_constraints: tuple[str, ...] = ()
    # The storage change made (``AlterTableStorage.description``), if any.
    set_storage: str | None = None
    # The comments set (``SetComments.description``), if any.
    set_comments: str | None = None
    refused: tuple[RepairRefusal, ...] = ()

    @property
    def changed(self) -> bool:
        return bool(
            self.renamed_columns
            or self.added_columns
            or self.added_indexes
            or self.added_checks
            or self.dropped_checks
            or self.added_guards
            or self.dropped_guards
            or self.added_triggers
            or self.dropped_triggers
            or self.rebuilt_indexes
            or self.dropped_indexes
            or self.altered_columns
            or self.added_uniques
            or self.dropped_uniques
            or self.renamed_constraints
            or self.added_foreign_keys
            or self.validated_constraints
            or self.set_storage is not None
            or self.set_comments is not None
        )


def _structural_index_difference(idx: Index, live: DbIndex) -> str | None:
    """How ``live`` differs from the declaration in what the catalog states
    structurally, or None when it does not."""
    if idx.unique != live.unique:
        return "declared unique" if idx.unique else "declared not unique"
    if idx.using.lower() != live.method:
        return f"access method {live.method}, declared {idx.using}"
    if bool(idx.where) != (live.predicate is not None):
        return "predicate added" if idx.where else "predicate removed"
    if idx.expressions or live.has_expressions:
        return None
    keys = [field_name.lstrip("-") for field_name in idx.fields]
    if live.columns[: live.key_count] != keys:
        return f"columns ({', '.join(live.columns[: live.key_count])})"
    if live.columns[live.key_count :] != list(idx.include):
        return "INCLUDE columns differ"
    # indoption bit 1 is DESC; a DESC key defaults to NULLS FIRST (bit 2).
    wanted = tuple(3 if field_name.startswith("-") else 0 for field_name in idx.fields)
    if idx.using.lower() == "btree" and live.options != wanted:
        return "column ordering differs"
    return None


def _rebuild(table: str, idx: Index, previous: str, reason: str) -> RebuildIndex:
    """The operation that replaces the live index with the declared one."""
    return RebuildIndex(
        table=table,
        name=_index_ddl_name(table, idx),
        create_sql=_generate_index_ddl(table, idx),
        previous=previous,
        reason=reason,
        index=idx,
    )


def _index_body(definition: str) -> str:
    """A ``pg_get_indexdef`` text without its index and table names.

    Its uniqueness and everything from the access method on — columns,
    operator classes, INCLUDE, storage parameters, predicate — which is what
    two definitions of one index are compared on.
    """
    unique = definition.startswith("CREATE UNIQUE INDEX")
    at = definition.find(" USING ")
    body = definition[at:] if at >= 0 else definition
    return ("UNIQUE" if unique else "") + body


# An empty copy of each table under repair, with the declared indexes built on
# it, so PostgreSQL deparses them exactly as it deparses the live ones.
# Temporary — in the session's own schema — and dropped when the transaction
# that made it commits.
_INDEX_PROBE_TABLE = "hyper_index_probe"


async def _deparse_declared_indexes(
    db,
    requests: Sequence[tuple[str, Sequence[Index], Sequence[ColumnRenameOp]]],
) -> list[list[str]]:
    """PostgreSQL's ``pg_get_indexdef`` text for each declared index.

    ``requests`` pairs a table with the declared indexes to deparse against
    it and the renames the model declares for it (applied to the copy, so a
    declaration over a renamed column reads the column it names); the answer
    holds one list per request, in the order given. Every
    table's probe is an empty ``LIKE`` copy with the indexes built on it, all
    of them made in one message and read back in one query inside one
    transaction, so the whole set costs catalog writes and no data, four
    round trips however many tables it covers, and nothing outlives the call.
    Runs only for a declared index whose live namesake agrees structurally and
    carries deparsed text — a partial or expression index — never on a
    request path.
    """
    if not requests:
        return []
    statements: list[str] = []
    probe_names: list[str] = []
    for table_position, (table, indexes, renames) in enumerate(requests):
        probe_table = f"{_INDEX_PROBE_TABLE}_{table_position}"
        statements.append(
            f"CREATE TEMP TABLE {probe_table} (LIKE {_qi(table)}) ON COMMIT DROP"
        )
        statements.extend(
            replace(op, table=probe_table).up_sql().rstrip(";")
            for op in renames
            if isinstance(op, RenameColumn)
        )
        for index_position, idx in enumerate(indexes):
            probe_name = f"{probe_table}_{index_position}"
            statements.append(
                _generate_index_ddl(probe_table, replace(idx, name=probe_name))
            )
            probe_names.append(f"pg_temp.{probe_name}")
    async with db.transaction():
        await db.execute_script(statements)
        rows = await db.query_tuples(
            "SELECT pg_catalog.pg_get_indexdef(to_regclass(p.name)) "
            "FROM unnest($1::text[]) WITH ORDINALITY AS p(name, position) "
            "ORDER BY p.position",
            probe_names,
        )
    definitions = iter(str(row[0]) for row in rows)
    return [[next(definitions) for _ in indexes] for _, indexes, _ in requests]


async def _count(db, sql: str) -> int:
    value = await db.query_val(sql)
    return int(value or 0)


#: How many offending rows a repair refusal names; the count covers the rest.
REFUSAL_EXAMPLE_ROWS = 5


async def _offending_rows(
    db, table: str, where_sql: str, label_sql: str, *, source_sql: str | None = None
) -> tuple[int, tuple[str, ...]]:
    """How many rows of ``table`` match ``where_sql``, and a few of them by key.

    ``source_sql`` reads the rows from somewhere else -- the table as a
    repair will leave it (:func:`_projected_rows_sql`) -- in place of the
    table itself.

    What a refusal over existing rows names: the count, so the operator knows
    how much there is, and up to :data:`REFUSAL_EXAMPLE_ROWS` rows by primary
    key, so they can find them — a count alone names no row. The second read
    runs only when the first found any.
    """
    source = _qi(table) if source_sql is None else source_sql
    rows = await _count(
        db,
        f"SELECT count(*) FROM {source} WHERE {where_sql}",  # noqa: S608 — identifiers quoted, condition compiled by the platform
    )
    if not rows:
        return 0, ()
    found = await db.query(
        f"SELECT {label_sql} AS hyper_row FROM {source} "  # noqa: S608 — identifiers quoted, condition compiled by the platform
        f"WHERE {where_sql} LIMIT {REFUSAL_EXAMPLE_ROWS}"
    )
    return rows, tuple(str(row["hyper_row"]) for row in found)


def _check_violation_where(check: CompiledCheck) -> str:
    """The rows a CHECK refuses: its condition is FALSE (NULL passes)."""
    return f"({check.condition_sql}) IS FALSE"


#: Column types whose added column takes a fresh sequence value per row: no
#: one expression stands for what the existing rows receive.
_SEQUENCE_TYPES: Final = frozenset({"SMALLSERIAL", "SERIAL", "BIGSERIAL"})


def _added_value_sql(op: AddColumn) -> str | None:
    """What every existing row holds in a column ``op`` adds -- its DEFAULT,
    else NULL -- in the column's type; None for a serial column."""
    if op.type_sql.strip().upper() in _SEQUENCE_TYPES:
        return None
    value = "NULL" if op.default_sql is None else f"({op.default_sql})"
    return f"{value}::{op.type_sql}"


def _renamed_rows_sql(table: str, renames: Sequence[ColumnRenameOp]) -> str:
    """``table``'s live rows under the names the plan reads them by.

    A plan is made against the table as its declared renames leave it
    (:func:`renamed_table`), before any RENAME runs; every count it takes
    reads this, so a column is found under its declared name — a derived
    table under the table's own name, the renamed columns aliased. Without
    a column rename it is the table itself.
    """
    aliases = [
        f"{_qi(op.old_name)} AS {_qi(op.new_name)}"
        for op in renames
        if isinstance(op, RenameColumn)
    ]
    if not aliases:
        return _qi(table)
    return f"(SELECT *, {', '.join(aliases)} FROM {_qi(table)}) AS {_qi(table)}"


def _projected_rows_sql(
    table: str, db_table: DbTable, projected: dict[str, str], rows_sql: str
) -> str:
    """``table``'s rows as a repair will leave them: every live column, a
    converted one as its conversion, and each added one as the value the rows
    receive -- a derived table under the table's own name, so a constraint's
    condition (unqualified quoted columns) and a row label read it unchanged.
    ``rows_sql`` is the live rows under the plan's names
    (:func:`_renamed_rows_sql`)."""
    columns = [
        f"{projected[name]} AS {_qi(name)}" if name in projected else _qi(name)
        for name in db_table.columns
    ]
    columns.extend(
        f"{value} AS {_qi(name)}"
        for name, value in projected.items()
        if name not in db_table.columns
    )
    return f"(SELECT {', '.join(columns)} FROM {rows_sql}) AS {_qi(table)}"


async def _plan_checks(
    db,
    table: str,
    model: ModelSchema,
    db_table: DbTable,
    candidates: tuple[AddCheckConstraint, ...],
    label_sql: str,
    refusals: list[RepairRefusal],
    converting: frozenset[str],
    projected: dict[str, str],
    rows_sql: str,
) -> tuple[tuple[AddCheckConstraint, ...], tuple[ValidateConstraint, ...]]:
    """The CHECK and EXCLUDE constraints a table gains, and the ones to validate.

    A CHECK is added ``NOT VALID`` and validated in a second statement
    (``apply``), so the rows already in the table never make the ADD fail in
    the middle of a repair: new writes are held to it the moment it commits,
    and when existing rows violate it the validation is not attempted — the
    refusal names the constraint, the count and some of the rows by key, and
    the next repair, finding it present but unvalidated, examines the rows
    again and validates it once they are fixed. An EXCLUDE constraint has no
    ``NOT VALID`` form, so over rows that violate it it is refused and not
    added. Reads only.
    """
    # A constraint over a column this same repair adds, or converts, reads
    # values the rows do not hold yet: the column is not there, or still holds
    # the old type (an int-valued enum's integer values over a column still
    # TEXT). A CHECK over such columns is counted over the rows AS THE REPAIR
    # WILL LEAVE THEM -- ``projected`` gives each added column the value
    # existing rows receive (its DEFAULT, else NULL) and each converted one
    # its conversion -- so the plan refuses what ``apply``'s VALIDATE will
    # refuse, the way an added NOT NULL column over a populated table is
    # refused: the doctor and ``status`` report what the repair will do. A
    # column with no projection (a serial, a column refused above) and every
    # EXCLUDE over a projected column are examined when added (a CHECK's
    # VALIDATE, an EXCLUDE's own count), and ``apply`` turns a refusal there
    # into the same named refusal.
    absent = {name for name in model.columns if name not in db_table.columns}
    deferred = (absent | set(converting)) - projected.keys()
    projection = _projected_rows_sql(table, db_table, projected, rows_sql)
    adds: list[AddCheckConstraint] = []
    for op in candidates:
        check = op.check
        if _check_reads_any(check, deferred) or (
            isinstance(check, CompiledExclude)
            and _check_reads_any(check, set(projected))
        ):
            adds.append(op)
            continue
        if isinstance(check, CompiledExclude):
            found = await db.query_one(exclusion_violation_sql(check))
            pairs = 0 if found is None else int(found["hyper_pairs"] or 0)
            if found is not None and pairs:
                refusals.append(
                    RepairRefusal(
                        table,
                        check.name,
                        "exclusion constraint declared; pairs of existing rows "
                        "violate it, so it is not added",
                        rows=pairs,
                        examples=(str(found["hyper_examples"]),),
                    )
                )
                continue
        elif check.validate:
            rows, examples = await _offending_rows(
                db,
                table,
                _check_violation_where(check),
                label_sql,
                source_sql=projection
                if _check_reads_any(check, set(projected))
                else rows_sql,
            )
            if rows:
                refusals.append(
                    RepairRefusal(
                        table,
                        check.name,
                        "check constraint declared; existing rows violate it "
                        "(added NOT VALID: new writes are held to it, the rows "
                        "already there are not)",
                        rows=rows,
                        examples=examples,
                    )
                )
        adds.append(op)

    declared = {
        check.name: check
        for check in model.checks
        if isinstance(check, CompiledCheck) and check.validate
    }
    validations: list[ValidateConstraint] = []
    for live in db_table.get_check_constraints():
        check = declared.get(live.name)
        if check is None or live.validated:
            continue
        # Over a converted column the rows are counted as converted
        # (``projected``); ``apply`` counts again after the conversion.
        rows, examples = await _offending_rows(
            db,
            table,
            _check_violation_where(check),
            label_sql,
            source_sql=projection
            if _check_reads_any(check, set(projected))
            else rows_sql,
        )
        if rows:
            refusals.append(
                RepairRefusal(
                    table,
                    check.name,
                    "check constraint is in place NOT VALID; existing rows "
                    "violate it, so it cannot be validated",
                    rows=rows,
                    examples=examples,
                )
            )
            continue
        validations.append(
            ValidateConstraint(
                table=table, name=check.name, condition_sql=check.condition_sql
            )
        )
    return tuple(adds), tuple(validations)


def _check_reads_any(check: CompiledCheck | CompiledExclude, columns: set[str]) -> bool:
    """Whether a constraint's condition or elements name any of ``columns``.

    The platform compiles every constraint with quoted identifiers, so a
    column it reads appears in its SQL as that quoted name.
    """
    if not columns:
        return False
    parts = [check.condition_sql or ""]
    if isinstance(check, CompiledExclude):
        parts.extend(sql for sql, _operator in check.elements)
    text = " ".join(parts)
    return any(_qi(column) in text for column in columns)


async def _plan_column_changes(
    db,
    model: ModelSchema,
    db_table: DbTable,
    refusals: list[RepairRefusal],
    label_sql: str,
    stale_checks: frozenset[str],
    rows_sql: str,
    views: Mapping[str, SqlView],
) -> tuple[
    tuple[ColumnAlteration, ...],
    dict[str, str],
    tuple[ColumnRowCheck, ...],
    tuple[DropIndex, ...],
    tuple[CycledView, ...],
]:
    """The type, nullability and DEFAULT changes a table's columns need.

    Returns the operations in execution order, the columns whose type
    changes (each with its conversion: the value a row holds once converted),
    the row conditions ``apply`` counts again under the table's
    lock before running them, and the declared indexes to drop before a
    converted enum column's ALTER (:func:`_enum_dependents`). A type change
    needs a conversion in :func:`column_conversion` (an enum column's,
    :func:`enum_column_conversion`)
    and every row to convert; a column tightened to NOT NULL needs no row to
    hold NULL — counted on the converted value when the type changes too, since
    an empty string becomes NULL. A change that fails either is a refusal
    naming the column and the row count, and nothing about that column is
    touched. Loosening a column (DROP NOT NULL) and a DEFAULT change never
    affect a row and are always applied.
    """
    table = model.table
    ops: list[ColumnAlteration] = []
    converting: dict[str, str] = {}
    row_checks: list[ColumnRowCheck] = []
    drop_first: list[DropIndex] = []
    cycled: list[CycledView] = []
    for change in SchemaDiffer.changed_columns(model, db_table):
        column = change.column
        live = change.live
        value_sql = _qi(column)
        conversion: TypeConversion | None = None
        dependents: tuple[DropIndex, ...] = ()
        over: tuple[CycledView, ...] = ()
        if change.new_type is not None:
            conversion = (
                column_conversion(live.type_display, change.new_type)
                if live.enum_type is None
                else enum_column_conversion(live.enum_type, change.new_type)
            )
            if conversion is not None and live.enum_type is not None:
                held = _enum_dependents(
                    model, db_table, column, live.enum_type, stale_checks, refusals
                )
                if held is None:
                    continue
                dependents = held
            if conversion is None:
                refusals.append(
                    RepairRefusal(
                        table,
                        column,
                        f"is {live.type_display}, declared {change.new_type}, and "
                        "the platform has no conversion between them",
                    )
                )
                continue
            held_views = _view_dependents(
                table,
                db_table,
                column,
                f"is {_live_type(live)}, declared {change.new_type}",
                views,
                refusals,
            )
            if held_views is None:
                continue
            over = held_views
            conversion = _shaped(conversion, change.model.json_shape)
            if not conversion.always_converts:
                unconvertible = ColumnRowCheck(
                    column=column,
                    where_sql=f"NOT ({conversion.convertible_sql(column)})",
                    reason=f"is {live.type_display}, declared {change.new_type}; "
                    "rows hold values that do not convert",
                    whole_column=True,
                )
                bad, examples = await _offending_rows(
                    db, table, unconvertible.where_sql, label_sql, source_sql=rows_sql
                )
                if bad:
                    refusals.append(
                        RepairRefusal(
                            table,
                            column,
                            unconvertible.reason,
                            rows=bad,
                            examples=examples,
                        )
                    )
                    continue
                row_checks.append(unconvertible)
            value_sql = conversion.using_sql(column)
        tighten = change.nullable is False
        if tighten:
            holds_null = ColumnRowCheck(
                column=column,
                where_sql=f"({value_sql}) IS NULL",
                reason="declared NOT NULL; rows hold NULL"
                + (" once converted" if conversion is not None else ""),
                whole_column=False,
            )
            nulls, examples = await _offending_rows(
                db, table, holds_null.where_sql, label_sql, source_sql=rows_sql
            )
            if nulls:
                refusals.append(
                    RepairRefusal(
                        table,
                        column,
                        holds_null.reason,
                        rows=nulls,
                        examples=examples,
                    )
                )
                tighten = False
            else:
                row_checks.append(holds_null)
        # A column loosened to NULL is loosened before its conversion: an
        # empty text converts to NULL, which the old NOT NULL would refuse.
        if change.nullable is True:
            ops.append(AlterColumnNullable(table=table, column=column, nullable=True))
        if conversion is not None and change.new_type is not None:
            converting[column] = value_sql
            drop_first.extend(dependents)
            cycled.extend(over)
            # A DEFAULT is an expression of the OLD type; PostgreSQL will not
            # carry it across a conversion it cannot cast, so it comes off
            # first and the model's goes on after.
            if live.has_default:
                ops.append(
                    AlterColumnDefault(
                        table=table,
                        column=column,
                        new_default=None,
                        old_default=live.default_expr,
                    )
                )
            ops.append(
                AlterColumnType(
                    table=table,
                    column=column,
                    old_type=live.type_display,
                    new_type=change.new_type,
                )
            )
            if change.model.default_sql is not None:
                ops.append(
                    AlterColumnDefault(
                        table=table,
                        column=column,
                        new_default=change.model.default_sql,
                    )
                )
        elif change.default_differs:
            ops.append(
                AlterColumnDefault(
                    table=table,
                    column=column,
                    new_default=change.model.default_sql,
                    old_default=live.default_expr,
                )
            )
        if tighten:
            ops.append(AlterColumnNullable(table=table, column=column, nullable=False))
    return (
        tuple(ops),
        converting,
        tuple(row_checks),
        tuple(drop_first),
        _merge_cycled(cycled),
    )


def _enum_dependents(
    model: ModelSchema,
    db_table: DbTable,
    column: str,
    enum_type: str,
    stale_checks: frozenset[str],
    refusals: list[RepairRefusal],
) -> tuple[DropIndex, ...] | None:
    """What stands in the way of converting an enum column to text.

    PostgreSQL carries an index or constraint across ``ALTER COLUMN TYPE`` by
    rewriting its definition over the new type, and a definition that compares
    the column with a literal of the enum (``state = 'queued'::jorbstate``)
    then has no operator: the ALTER is refused naming neither. A declared
    index of that kind is dropped first and built again as declared once the
    column is text (the returned drops; ``_plan_for`` adds the rebuilds); a
    stale derived CHECK is already dropped before any conversion. Anything
    else — an index or constraint the model does not declare — is the
    operator's: a refusal names it, the column is left as it is, and None is
    returned.
    """
    declared = {_index_ddl_name(model.table, idx) for idx in model.meta_indexes}
    drops: list[DropIndex] = []
    blocking: list[str] = []
    for index in db_table.indexes:
        if column not in _sql_names(index.definition or "") or not _reads_enum_type(
            index.definition, enum_type
        ):
            continue
        if index.name in declared:
            drops.append(
                DropIndex(
                    name=index.name,
                    table=model.table,
                    columns=[column],
                    definition=index.definition,
                )
            )
        else:
            blocking.append(f"index {index.name}")
    blocking.extend(
        f"constraint {constraint.name}"
        for constraint in db_table.constraints
        if constraint.name not in stale_checks
        and column in constraint.columns
        and _reads_enum_type(constraint.definition, enum_type)
    )
    if blocking:
        refusals.append(
            RepairRefusal(
                model.table,
                column,
                f"is the enum type {enum_type}, declared text; "
                f"{', '.join(blocking)} compare it with a literal of that type, "
                "which PostgreSQL cannot carry to a text column — drop them (or "
                "declare the index in Meta.indexes) so the column converts",
            )
        )
        return None
    return tuple(drops)


@dataclass(frozen=True, slots=True)
class CycledView:
    """A declared view a repair drops before converting columns it reads and
    creates again, as declared, after them — in the conversion's transaction.

    ``columns`` are the table's columns being converted that it reads
    (directly or through another view); ``depth`` orders the drops (deepest
    first) and the creations (shallowest first).
    """

    view: SqlView
    depth: int
    columns: frozenset[str]


def _view_dependents(
    table: str,
    db_table: DbTable,
    column: str,
    change: str,
    declared: Mapping[str, SqlView],
    refusals: list[RepairRefusal],
) -> tuple[CycledView, ...] | None:
    """The views a conversion of ``column`` meets, each a declared one to
    drop and create again around it — or None, a refusal naming the rest.

    PostgreSQL refuses ``ALTER COLUMN ... TYPE`` on a column a view reads,
    naming no decision. A view the models declare (``Meta.views``, in the
    table's schema) is dropped before the conversion and created again as
    declared after it, with every view over it. Any other — undeclared, in
    another schema, a materialized view — is the operator's: the refusal
    names it, the column is left as it is. ``change`` says what the column
    is and is declared, as the refusal states it.
    """
    meeting = [view for view in db_table.dependent_views if column in view.columns]
    if not meeting:
        return ()
    blocking = [
        view.label(db_table.schema)
        for view in meeting
        if view.materialized
        or view.schema != db_table.schema
        or view.name not in declared
    ]
    if blocking:
        refusals.append(
            RepairRefusal(
                table,
                column,
                f"{change}; {', '.join(blocking)} "
                f"{'reads' if len(blocking) == 1 else 'read'} it, and PostgreSQL "
                "changes no type of a column a view reads — declare the view in "
                "Meta.views (it is dropped and created again around the "
                "conversion) or drop it",
            )
        )
        return None
    return tuple(
        CycledView(
            view=declared[view.name], depth=view.depth, columns=frozenset((column,))
        )
        for view in meeting
    )


def _merge_cycled(views: Sequence[CycledView]) -> tuple[CycledView, ...]:
    """One entry per view, the columns it meets together, deepest first."""
    merged: dict[str, CycledView] = {}
    for view in views:
        known = merged.get(view.view.name)
        merged[view.view.name] = (
            view
            if known is None
            else replace(
                known,
                depth=max(known.depth, view.depth),
                columns=known.columns | view.columns,
            )
        )
    return tuple(sorted(merged.values(), key=lambda v: (-v.depth, v.view.name)))


def _undeclared_columns(
    model: ModelSchema,
    db_table: DbTable,
    refusals: list[RepairRefusal],
    refused: frozenset[str],
) -> tuple[str, ...]:
    """Columns on the table its model does not declare.

    Dropping one would destroy its data, so the repair never does. One that
    accepts a missing value costs the model nothing and is reported. One that
    is NOT NULL with no DEFAULT refuses every insert the model makes — the
    insert does not name it — and is a refusal. ``refused`` names columns
    already refused for another reason (an undeclared rename), not reported
    twice.
    """
    kept: list[str] = []
    for name, column in db_table.columns.items():
        if name in model.columns or name in refused:
            continue
        if not column.nullable and not column.has_default:
            refusals.append(
                RepairRefusal(
                    model.table,
                    name,
                    "is NOT NULL with no DEFAULT and the model does not declare "
                    "it — every insert the model makes omits it and fails",
                )
            )
        else:
            kept.append(name)
    return tuple(kept)


def _index_key_sql(idx: Index) -> tuple[str, ...]:
    """A declared index's key as SQL: its quoted columns, or its expressions."""
    if idx.expressions:
        return tuple(idx.expressions)
    return tuple(_qi(name.lstrip("-")) for name in idx.fields)


async def _plan_indexes(
    db,
    model: ModelSchema,
    db_table: DbTable,
    creates: tuple[Operation, ...],
    rebuilds: tuple[RebuildIndex, ...],
    missing: frozenset[str],
    unconverted: frozenset[str],
    projected: dict[str, str],
    refusals: list[RepairRefusal],
    rows_sql: str,
) -> tuple[tuple[Operation, ...], tuple[RebuildIndex, ...]]:
    """The indexes a repair creates and rebuilds, each one it can.

    An index over a column the table will still lack is refused by name
    (PostgreSQL's "column does not exist" names no decision); one over a
    column whose conversion was refused waits for it. A UNIQUE index — new,
    or a rebuild that changes what it holds unique — over rows that already
    share a key is refused naming the index, the count of those rows and some
    of the keys, so the operator decides which rows go; it is not attempted.
    The rows are counted as the repair leaves them (``projected``): a key
    over a column it adds holds the value every existing row receives.
    """
    table = model.table
    candidates = frozenset(model.columns) | frozenset(db_table.columns)
    projection = _projected_rows_sql(table, db_table, projected, rows_sql)

    def reads_of(op: Operation) -> frozenset[str]:
        if isinstance(op, CreateDeclaredIndex):
            return index_columns_read(op.index, candidates)
        if isinstance(op, RebuildIndex):
            return index_columns_read(op.index, candidates)
        if isinstance(op, CreateIndex):
            return frozenset(op.columns)
        if isinstance(op, CreateVectorIndex):
            return frozenset((op.column,))
        return frozenset()

    async def admitted(op: Operation, name: str, idx: Index | None) -> bool:
        reads = reads_of(op)
        if reads & missing:
            refusals.append(
                RepairRefusal(
                    table,
                    name,
                    f"index is declared over {', '.join(sorted(reads & missing))}, "
                    "which this repair does not add",
                )
            )
            return False
        if reads & unconverted:
            return False
        if idx is None or not idx.unique:
            return True
        shared, keys = await _shared_keys(
            db,
            table,
            _index_key_sql(idx),
            where_sql=idx.where,
            source_sql=projection if reads & projected.keys() else rows_sql,
        )
        if not shared:
            return True
        refusals.append(
            RepairRefusal(table, name, _shared_key_reason(idx), shared, keys)
        )
        return False

    kept_creates: list[Operation] = []
    for op in creates:
        if isinstance(op, CreateDeclaredIndex):
            if await admitted(op, op.name, op.index):
                kept_creates.append(op)
        elif isinstance(op, CreateIndex | CreateVectorIndex):
            name = (
                op.name
                if isinstance(op, CreateIndex)
                else f"idx_{op.table}_{op.column}_{op.index_type}"
            )
            if await admitted(op, name, None):
                kept_creates.append(op)
        else:
            kept_creates.append(op)
    kept_rebuilds = [op for op in rebuilds if await admitted(op, op.name, op.index)]
    return tuple(kept_creates), tuple(kept_rebuilds)


def _shared_key_reason(idx: Index) -> str:
    """What a refusal says of a UNIQUE index over rows that share a key."""
    key = ", ".join(idx.expressions or tuple(name.lstrip("-") for name in idx.fields))
    where = f" WHERE {idx.where}" if idx.where else ""
    return (
        f"unique index ({key}){where} is declared; rows share a key, so it is "
        "not built — decide which of them stay"
    )


async def _shared_keys(
    db,
    table: str,
    keys_sql: Sequence[str],
    nulls_distinct: bool = True,
    *,
    where_sql: str | None = None,
    source_sql: str | None = None,
) -> tuple[int, tuple[str, ...]]:
    """Rows sharing their key with another row, and a few of the shared keys.

    ``keys_sql`` is the key as SQL — quoted columns, or a unique index's
    expressions — and ``where_sql`` a partial index's predicate: only rows it
    admits are in the key. With ``nulls_distinct`` a key holding a NULL never
    collides; without it NULLs compare equal, as GROUP BY already groups them.
    ``source_sql`` reads the rows as a repair will leave them
    (:func:`_projected_rows_sql`) in place of the table. Returns the count of
    rows in a shared key and up to :data:`REFUSAL_EXAMPLE_ROWS` of the keys,
    as ``(3, 7)``: what an operator searches for.
    """
    keys = ", ".join(f"({key})" for key in keys_sql)
    conditions = [f"({key}) IS NOT NULL" for key in keys_sql] if nulls_distinct else []
    if where_sql:
        conditions.append(f"({where_sql})")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    source = _qi(table) if source_sql is None else source_sql
    found = await db.query_one(
        "SELECT COALESCE(sum(n), 0) AS hyper_rows, "  # noqa: S608 — identifiers quoted, keys and predicate declared by the model
        f"(array_agg(hyper_key ORDER BY hyper_key))[1:{REFUSAL_EXAMPLE_ROWS}] "
        "AS hyper_keys FROM (SELECT count(*) AS n, "
        f"ROW({keys})::text AS hyper_key FROM {source}{where} "
        f"GROUP BY {keys} HAVING count(*) > 1) AS dup"
    )
    rows = 0 if found is None else int(found["hyper_rows"] or 0)
    shared = () if found is None or not rows else tuple(found["hyper_keys"] or ())
    return rows, tuple(str(key) for key in shared)


def _framework_unique_names(table: str, columns: tuple[str, ...]) -> frozenset[str]:
    """The names the framework gives a UNIQUE constraint on ``columns``.

    The one every producer writes (``unique_constraint_name``) and the one
    ``makemigrations`` once wrote. A live unique constraint the model no longer
    declares is dropped only under one of these names: any other is somebody
    else's, and is reported rather than touched.
    """
    return frozenset(
        {
            unique_constraint_name(table, columns),
            legacy_unique_constraint_name(table, columns),
        }
    )


async def _plan_uniques(
    db,
    model: ModelSchema,
    db_table: DbTable,
    refusals: list[RepairRefusal],
    added: frozenset[str],
    projected: dict[str, str],
    rows_sql: str,
) -> tuple[
    tuple[AddUniqueConstraint, ...],
    tuple[DropConstraint, ...],
    tuple[str, ...],
    tuple[RenameConstraint, ...],
]:
    """UNIQUE constraints to add or replace, to drop, to report and to rename.

    A declared key the table lacks is added — refused, naming the rows, when
    existing rows share a value. A declared key the table holds under the name
    ``makemigrations`` once gave it is renamed to the one every producer now
    gives it. A live constraint over the same columns in another order is
    replaced (the rows already satisfy the new one: it is the same set). A
    framework-named constraint the model no longer declares is dropped — after
    the indexes, so one the model now states as a unique index is in place
    first; any other undeclared one is reported.

    A key over a column this same repair adds (``added``) is counted over the
    rows as the repair leaves them (``projected``: the value the ADD gives
    every existing row) — a key a release added together with its column. A
    key over a new serial column cannot collide; one over a column the repair
    does not add (refused above) is refused by name, since its ADD would be.
    """
    table = model.table
    projection = _projected_rows_sql(table, db_table, projected, rows_sql)
    live = db_table.get_unique_constraints()
    by_columns = {tuple(c.columns): c for c in live}
    claimed: set[str] = set()
    adds: list[AddUniqueConstraint] = []
    renames: list[RenameConstraint] = []
    for columns, nulls_distinct in model.declared_uniques():
        name = unique_constraint_name(table, columns)
        existing = by_columns.get(columns)
        if existing is not None and existing.nulls_distinct == nulls_distinct:
            claimed.add(existing.name)
            if existing.name != name and existing.name == (
                legacy_unique_constraint_name(table, columns)
            ):
                renames.append(
                    RenameConstraint(table=table, name=existing.name, new_name=name)
                )
            continue
        # The same column set under another order or another NULL rule is
        # replaced. Only a replacement that makes NULLs collide can meet rows
        # the live constraint admitted; that one counts them first.
        replaced = (
            existing
            if existing is not None
            else next(
                (
                    c
                    for c in live
                    if c.name not in claimed
                    and len(c.columns) == len(columns)
                    and set(c.columns) == set(columns)
                ),
                None,
            )
        )
        absent = [c for c in columns if c not in db_table.columns]
        not_added = [c for c in absent if c not in added]
        if not_added:
            refusals.append(
                RepairRefusal(
                    table,
                    name,
                    f"UNIQUE ({', '.join(columns)}) is declared over "
                    f"{', '.join(not_added)}, which this repair does not add",
                )
            )
            continue
        tightens = replaced is None or (replaced.nulls_distinct and not nulls_distinct)
        # A column added as a serial gives every existing row its own value.
        distinct_by_serial = any(c not in projected for c in absent)
        if tightens and not distinct_by_serial:
            shared, keys = await _shared_keys(
                db,
                table,
                [_qi(c) for c in columns],
                nulls_distinct,
                source_sql=projection
                if any(c in projected for c in columns)
                else rows_sql,
            )
            if shared:
                nulls = "" if nulls_distinct else "NULLS NOT DISTINCT "
                refusals.append(
                    RepairRefusal(
                        table,
                        name,
                        f"UNIQUE {nulls}({', '.join(columns)}) is declared; rows "
                        f"share a value",
                        rows=shared,
                        examples=keys,
                    )
                )
                if replaced is not None:
                    claimed.add(replaced.name)
                continue
        if replaced is not None:
            claimed.add(replaced.name)
        adds.append(
            AddUniqueConstraint(
                table=table,
                name=name,
                columns=columns,
                replaces=None if replaced is None else replaced.name,
                nulls_distinct=nulls_distinct,
            )
        )
    drops: list[DropConstraint] = []
    kept: list[str] = []
    for constraint in live:
        if constraint.name in claimed:
            continue
        columns = tuple(constraint.columns)
        if constraint.name in _framework_unique_names(table, columns):
            drops.append(
                DropConstraint(
                    table=table,
                    name=constraint.name,
                    sql_clause=unique_clause(columns, constraint.nulls_distinct),
                )
            )
        else:
            kept.append(constraint.name)
    return tuple(adds), tuple(drops), tuple(kept), tuple(renames)


async def _plan_foreign_keys(
    db,
    model: ModelSchema,
    db_table: DbTable,
    converting: frozenset[str],
    refusals: list[RepairRefusal],
    rows_sql: str,
) -> tuple[
    tuple[RenameConstraint, ...],
    tuple[AddForeignKey, ...],
    tuple[ValidateConstraint, ...],
]:
    """Foreign keys to rename, add, replace or validate, each over rows that
    satisfy it.

    A key under the name ``makemigrations`` once gave it
    (``legacy_foreign_key_name``) is renamed to the one every producer gives
    it now (``foreign_key_name``) — the definition and the rows are untouched,
    so the rename is never refused; any other name is somebody's choice and is
    kept. A declared key the column lacks is added; one whose ``ON DELETE``
    action the model states differently is replaced; one left ``NOT VALID`` is
    validated. Each is refused — naming the rows that reference nothing — when
    existing rows would violate it. The column is compared as text when its
    type is changing in the same repair, so the count reads the rows as they
    are now.
    """
    table = model.table
    existing = {tuple(c.columns): c for c in db_table.get_fk_constraints()}
    renames: list[RenameConstraint] = []
    adds: list[AddForeignKey] = []
    validations: list[ValidateConstraint] = []
    for column, model_col in model.columns.items():
        if not model_col.foreign_key or column not in db_table.columns:
            continue
        target_table, target_column = foreign_key_target(model_col.foreign_key)
        on_delete = _normalize_on_delete(model_col.on_delete)
        scope = model_col.fk_scope
        live = existing.get(model_col.fk_columns())
        name = foreign_key_name(table, column, scope)
        live_name = None if live is None else live.name
        if (
            scope is None
            and live_name != name
            and live_name == legacy_foreign_key_name(table, column)
        ):
            renames.append(RenameConstraint(table=table, name=live_name, new_name=name))
            live_name = name
        # A key keyed with the row scope supersedes the single-column key an
        # older release created: replaced in the same transaction.
        superseded = existing.get((column,)) if scope is not None else None
        op: AddForeignKey | ValidateConstraint
        if live is None:
            op = AddForeignKey(
                table=table,
                name=name,
                column=column,
                target_table=target_table,
                target_column=target_column,
                on_delete=on_delete,
                replaces=None if superseded is None else superseded.name,
                scope=scope,
            )
        elif foreign_key_action_drifts(model_col, live):
            op = AddForeignKey(
                table=table,
                name=live_name,
                column=column,
                target_table=target_table,
                target_column=target_column,
                on_delete=on_delete,
                replaces=live_name,
                scope=scope,
            )
        elif not live.validated:
            op = ValidateConstraint(table=table, name=live_name)
        else:
            continue
        if not await db.query_val("SELECT to_regclass($1) IS NOT NULL", target_table):
            refusals.append(
                RepairRefusal(
                    table,
                    column,
                    f"references {target_table}, which is not in this database",
                )
            )
            continue
        local = f"c.{_qi(column)}"
        remote = f"p.{_qi(target_column)}"
        if column in converting:
            local, remote = f"{local}::text", f"{remote}::text"
        same_scope = "" if scope is None else f" AND p.{_qi(scope)} = c.{_qi(scope)}"
        orphans = await _count(
            db,
            f"SELECT count(*) FROM {rows_sql} c WHERE c.{_qi(column)} IS NOT NULL "  # noqa: S608 — identifiers quoted
            f"AND NOT EXISTS (SELECT 1 FROM {_qi(target_table)} p "
            f"WHERE {remote} = {local}{same_scope})",
        )
        if orphans:
            reason = (
                f"foreign key to {target_table}.{target_column} is declared; "
                f"rows name a {target_table} row that does not exist"
                if scope is None
                else f"foreign key to {target_table}.{target_column} keyed with "
                f"{scope} is declared; rows name a {target_table} row that does "
                f"not exist or belongs to another {scope}"
            )
            refusals.append(RepairRefusal(table, column, reason, rows=orphans))
            continue
        if isinstance(op, AddForeignKey):
            adds.append(op)
        else:
            validations.append(op)
    return tuple(renames), tuple(adds), tuple(validations)


class SchemaRepairer:
    """Bring a live table forward to its model without touching its rows.

    A table created by an older version of a model keeps the shape it was
    created with: ``CREATE TABLE IF NOT EXISTS`` sees a table of that name and
    does nothing, forever. Every write that names a column added to the model
    since then fails on a database that has been in service the longest, while
    a database created this morning is fine — the worst possible failure mode,
    because it never shows up in development.

    The repair is the migration system's own diff, applied to one table at a
    time, and it either makes the table its model's or refuses by name. Every
    change it makes keeps each row's meaning:

    - columns: the missing ones are added; a column whose TYPE differs is
      converted through :func:`column_conversion` — the platform's one table
      of conversions, each with the predicate for the rows that convert — and
      one tightened to NOT NULL is tightened when no row holds NULL, all in one
      transaction; DEFAULTs are set to the model's and loosened columns
      loosened;
    - indexes: the missing ones are created, a declared one whose live
      definition differs (columns, uniqueness, predicate) is rebuilt under its
      name, and a per-field index the model withdrew is dropped;
    - UNIQUE constraints: a declared one the table lacks is added, one over the
      same columns in another order is replaced in one transaction, and a
      framework-named one the model no longer declares is dropped once what
      supersedes it is in;
    - foreign keys: a declared one the column lacks is added ``NOT VALID`` then
      validated (a brief lock, then a scan that lets writes continue), one
      whose ``ON DELETE`` differs is replaced, one left unvalidated is
      validated;
    - CHECK and EXCLUDE constraints and ``Meta.acyclic_parent`` guards, as
      declared, a derived one whose derivation changed replaced; a CHECK is
      added ``NOT VALID`` then validated, so rows that violate it leave it in
      place binding new writes and are refused by name (count and some rows by
      primary key) instead of failing the repair part-way; one left
      unvalidated is validated once its rows allow;
    - the row triggers ``Meta.counters``, ``Meta.append_only`` and
      ``Meta.change_token`` install: a missing one added, one the model no
      longer declares in that form dropped, together in one transaction.

    What would change a row's meaning is refused, naming the table, the column
    or constraint and — when rows are the reason — how many and up to
    :data:`REFUSAL_EXAMPLE_ROWS` of them by primary key: a type pair with
    no conversion, rows that do not convert, NULLs under a NOT NULL, rows a new
    UNIQUE or foreign key would violate, a NOT NULL column with no value to
    give existing rows, an undeclared NOT NULL column no insert fills.
    :meth:`repair_all` applies everything else and then raises
    :class:`SchemaRepairRefused` with them all, so a startup that provisions
    through it never serves from a table that is not its model's. It never
    drops a column: one the model does not declare, that a missing value
    satisfies, is reported by the doctor and kept.

    Running it twice is running it once: the second pass introspects the
    repaired table, finds nothing to do, and issues no DDL at all.
    """

    @classmethod
    async def plan(cls, db, model_class, schema: str | None = None) -> TableRepairPlan:
        """Diff ONE live table against ONE model, additively. Reads only."""
        (plan,) = await cls.plan_many(db, [model_class], schema=schema)
        return plan

    @classmethod
    async def plan_many(
        cls,
        db,
        model_classes: list[type],
        schema: str | None = None,
        views: tuple[SqlView, ...] | None = None,
    ) -> tuple[TableRepairPlan, ...]:
        """Plan a whole set of tables off ONE catalog walk.

        The walk reads every table in a fixed number of queries, and the
        declared partial and expression indexes of every table are deparsed
        together, so planning thirty tables costs about what planning one
        does. A startup path that checks every table of a subsystem, and the
        doctor check that reports the same drift, both want exactly this.

        ``views`` are the declared views (``Meta.views``) a conversion may
        drop and create again around a column they read; None reads them off
        ``model_classes``. A view declared on a model outside the set is
        passed here (``provision_tables`` passes every model's).
        """
        models = [ModelExtractor.extract(mc) for mc in model_classes]
        declared_views: dict[str, SqlView] = {}
        for view in (
            views if views is not None else tuple(v for m in models for v in m.views)
        ):
            declared_views.setdefault(view.name, view)
        snapshot = await DatabaseIntrospector.introspect(
            db, schema=schema, only_tables=frozenset(m.table for m in models)
        )
        # Each live table read as the model's declared renames leave it, so
        # a renamed column is one RENAME and not a missing column, an
        # undeclared one and every index over it.
        views: list[_TableView | None] = []
        for model in models:
            live = snapshot.tables.get(model.table)
            if live is None:
                views.append(None)
                continue
            renames = declared_renames(model, live)
            table = renamed_table(live, renames)
            additive = SchemaDiffer.additive_ops(model, table)
            # A declared index whose live namesake needs PostgreSQL's deparse
            # is probed on an empty copy of the table — but only when every
            # column it reads is already there in its declared type. One over
            # a column this repair adds or converts would be built over the
            # wrong column (or none, or an enum that refuses the predicate's
            # literal), so it is settled after the columns are (``_plan_for``).
            unsettled = frozenset(
                name for name in model.columns if name not in table.columns
            ) | frozenset(
                change.column
                for change in SchemaDiffer.changed_columns(model, table)
                if change.new_type is not None
            )
            candidates = frozenset(model.columns) | frozenset(table.columns)
            ready = tuple(
                probe
                for probe in additive.index_probes
                if not index_columns_read(probe.index, candidates) & unsettled
            )
            views.append(
                _TableView(
                    table=table,
                    renames=renames,
                    additive=replace(additive, index_probes=ready),
                    deferred_probes=tuple(
                        probe for probe in additive.index_probes if probe not in ready
                    ),
                )
            )
        probing = [
            (
                model.table,
                [probe.index for probe in view.additive.index_probes],
                view.renames,
            )
            for model, view in zip(models, views, strict=True)
            if view is not None and view.additive.index_probes
        ]
        deparsed = iter(await _deparse_declared_indexes(db, probing))
        plans: list[TableRepairPlan] = []
        for model, view in zip(models, views, strict=True):
            if view is None:
                plans.append(TableRepairPlan(table=model.table, exists=False))
                continue
            declared = next(deparsed) if view.additive.index_probes else []
            plans.append(await cls._plan_for(db, model, view, declared, declared_views))
        return tuple(plans)

    @staticmethod
    async def _plan_for(
        db,
        model: ModelSchema,
        view: _TableView,
        declared: list[str],
        views: Mapping[str, SqlView],
    ) -> TableRepairPlan:
        """Turn one already-introspected table into its repair plan.

        ``view`` is the table as its declared renames leave it, with its
        additive diff, and ``declared`` the deparsed text of that diff's
        ``index_probes``, in order. Reads only. The row
        counts a refusal names are taken here, so the doctor reports exactly
        what a repair would refuse without making it.
        """
        db_table = view.table
        additive = view.additive
        refusals: list[RepairRefusal] = []

        # A column the model does not declare beside one the table lacks is
        # what a rename the model does not declare leaves — of the same type
        # or not. Adding the new column would leave every row's value in the
        # old one, so neither side is touched: the operator declares the
        # rename or drops the column. With several on either side no pair is
        # guessed: every one is named.
        guessed = undeclared_rename_candidates(model, db_table)
        candidates = additive.columns
        if guessed is not None:
            refusals.extend(_rename_refusals(model, db_table, guessed))
            candidates = tuple(op for op in candidates if op.column not in guessed.new)

        # A NOT NULL column with no DEFAULT is addable only while the table is
        # empty; on a populated table PostgreSQL has no value to write into the
        # existing rows and rejects the statement. Probe for rows ONLY when
        # such a column is actually missing, so the common repair costs no
        # extra query.
        needs_value = [
            op for op in candidates if not op.nullable and op.default_sql is None
        ]
        safe = candidates
        if needs_value:
            populated = await db.query_val(
                f"SELECT EXISTS (SELECT 1 FROM {_qi(model.table)})"
            )
            if populated:
                blocked = {op.column for op in needs_value}
                refusals.extend(
                    RepairRefusal(
                        model.table,
                        column,
                        "declared NOT NULL with no DEFAULT and missing from a "
                        "table that holds rows — there is no value to give them",
                    )
                    for column in sorted(blocked)
                )
                safe = tuple(op for op in candidates if op.column not in blocked)
        added = frozenset(op.column for op in safe)
        # Columns the model declares that the table will still lack after
        # this repair: nothing over them (an index, a CHECK, a trigger) can be
        # created yet, and each is refused by name rather than by PostgreSQL's
        # "column does not exist".
        missing = (
            frozenset(name for name in model.columns if name not in db_table.columns)
            - added
        )

        rebuilds = list(additive.rebuild_indexes)
        for probe, definition in zip(additive.index_probes, declared, strict=True):
            live = probe.live.definition or ""
            if _index_body(definition) != _index_body(live):
                rebuilds.append(
                    _rebuild(model.table, probe.index, live, "definition differs")
                )

        label_sql = row_label_sql(db_table.get_pk_columns())
        rows_sql = _renamed_rows_sql(model.table, view.renames)
        (
            alter_columns,
            conversions,
            column_row_checks,
            drop_first,
            cycle_views,
        ) = await _plan_column_changes(
            db,
            model,
            db_table,
            refusals,
            label_sql,
            frozenset(op.name for op in additive.stale_checks),
            rows_sql,
            views,
        )
        converting = frozenset(conversions)
        # A declared index over a column this repair adds or converts is built
        # again once the column is what the model declares: its live
        # namesake was made over the column as it was.
        candidates_read = frozenset(model.columns) | frozenset(db_table.columns)
        rebuilt = {op.name for op in rebuilds}
        for probe in view.deferred_probes:
            reads = index_columns_read(probe.index, candidates_read)
            if reads & missing or not reads & (added | converting):
                continue
            if probe.name not in rebuilt:
                rebuilds.append(
                    _rebuild(
                        model.table,
                        probe.index,
                        probe.live.definition or "",
                        "its columns change in this repair",
                    )
                )
                rebuilt.add(probe.name)
        for op in drop_first:
            if op.name in rebuilt:
                continue
            idx = next(
                idx
                for idx in model.meta_indexes
                if _index_ddl_name(model.table, idx) == op.name
            )
            live_index = next(i for i in db_table.indexes if i.name == op.name)
            rebuilds.append(
                _rebuild(
                    model.table,
                    idx,
                    live_index.definition or "",
                    "it read the column as an enum",
                )
            )
            rebuilt.add(op.name)
        # The rows as this repair leaves them, for counting a CHECK over a
        # column it adds or converts (_plan_checks): an added column holds
        # what the ADD gives existing rows, a converted one its conversion.
        projected = dict(conversions)
        for op in safe:
            value = _added_value_sql(op)
            if value is not None:
                projected[op.column] = value
        # A column whose type change was refused keeps its old type, so a
        # CHECK written over the declared type (an int-valued enum's integer
        # values on a column still TEXT) cannot be added to it yet: PostgreSQL
        # would refuse it with an operator error instead of the refusal that
        # names the rows. It is added by the repair that converts the column.
        unconverted = {
            change.column
            for change in SchemaDiffer.changed_columns(model, db_table)
            if change.new_type is not None and change.column not in converting
        }
        held = unconverted | missing
        add_checks, check_validations = await _plan_checks(
            db,
            model.table,
            model,
            db_table,
            tuple(op for op in additive.checks if not _check_reads_any(op.check, held)),
            label_sql,
            refusals,
            converting,
            projected,
            rows_sql,
        )
        add_indexes, rebuild_indexes = await _plan_indexes(
            db,
            model,
            db_table,
            additive.indexes,
            tuple(rebuilds),
            missing,
            frozenset(unconverted),
            projected,
            refusals,
            rows_sql,
        )
        undeclared_columns = _undeclared_columns(
            model,
            db_table,
            refusals,
            frozenset() if guessed is None else frozenset(guessed.old),
        )
        (
            add_uniques,
            drop_uniques,
            undeclared_uniques,
            unique_renames,
        ) = await _plan_uniques(
            db,
            model,
            db_table,
            refusals,
            added,
            projected,
            rows_sql,
        )
        fk_renames, add_fks, validations = await _plan_foreign_keys(
            db, model, db_table, converting, refusals, rows_sql
        )
        renames = (*unique_renames, *fk_renames)

        def reads_missing(sql: str) -> bool:
            return bool(_sql_names(sql) & missing)

        return TableRepairPlan(
            table=model.table,
            exists=True,
            rename_columns=view.renames,
            add_columns=safe,
            add_indexes=add_indexes,
            add_checks=add_checks,
            drop_stale_checks=additive.stale_checks,
            # A declared exclusion refused over existing rows keeps the one
            # it replaces on (``AdditiveOps.stale_excludes``).
            drop_stale_excludes=()
            if {refusal.subject for refusal in refusals}
            & {
                check.name
                for check in model.checks
                if isinstance(check, CompiledExclude)
            }
            else additive.stale_excludes,
            # A guard or trigger over a column the table still lacks waits
            # for it (its refusal names the column); the one it replaces
            # stays until then.
            add_guards=tuple(
                op for op in additive.guards if not reads_missing(op.guard.create_sql())
            ),
            drop_stale_guards=additive.stale_guards
            if all(not reads_missing(op.guard.create_sql()) for op in additive.guards)
            else (),
            add_triggers=tuple(
                op
                for op in additive.triggers
                if not reads_missing(op.trigger.create_sql())
            ),
            drop_stale_triggers=additive.stale_triggers
            if all(
                not reads_missing(op.trigger.create_sql()) for op in additive.triggers
            )
            else (),
            rebuild_indexes=rebuild_indexes,
            drop_stale_indexes=additive.stale_indexes,
            alter_columns=alter_columns,
            column_row_checks=column_row_checks,
            drop_before_conversion=drop_first,
            cycle_views=cycle_views,
            add_uniques=add_uniques,
            drop_stale_uniques=drop_uniques,
            rename_constraints=renames,
            add_foreign_keys=add_fks,
            validate_constraints=(*validations, *check_validations),
            set_storage=additive.storage,
            set_comments=additive.comments,
            refusals=tuple(refusals),
            undeclared_columns=undeclared_columns,
            undeclared_uniques=undeclared_uniques,
            row_label_sql=label_sql,
        )

    @staticmethod
    async def apply(db, plan: TableRepairPlan) -> TableRepair:
        """Execute a plan's operations, logging each one as it is done.

        Columns first — the missing ones added, then every type, nullability
        and DEFAULT change in ONE transaction, so a conversion PostgreSQL
        refuses part-way leaves every column as it was. That transaction first
        locks the table and counts again the rows the plan found none of —
        values that do not convert, NULLs under a tightening — so a row
        written since the plan becomes a refusal naming it by key, and that
        column's change is not made, rather than an ALTER PostgreSQL refuses
        naming no row. Then the indexes, then
        the UNIQUE constraints (a replaced one created before its predecessor
        is dropped, in one transaction; a withdrawn one dropped only after the
        index that supersedes it exists), then the foreign keys (one found
        under the name the framework once gave renamed to the one it gives
        now, a missing one added ``NOT VALID`` then ``VALIDATE``d), then CHECKs
        and hierarchy guards.

        A statement PostgreSQL refuses raises with the statement noted on it,
        and nothing swallows it; only the "already exists" outcome of a
        concurrent repair is treated as done. The plan's refusals are not
        applied — they are returned on the repair for
        :meth:`repair_all` to raise.
        """
        table = plan.table

        def did(action: str) -> None:
            logger.info(
                "Schema repair on {table}: {action}", table=table, action=action
            )

        # Every statement waits at most SETUP_DDL_LOCK_TIMEOUT_MS for a lock
        # on the table (or a table a new foreign key references) and then
        # raises naming the backends holding it — a repair at startup never
        # queues forever behind a writer that left a transaction open.
        scope = [table]
        for fk_op in plan.add_foreign_keys:
            if fk_op.target_table not in scope:
                scope.append(fk_op.target_table)

        async def ddl(sql: str) -> None:
            await execute_bounded_ddl(db, sql, scope)

        added_columns: list[str] = []
        added_indexes: list[str] = []
        added_checks: list[str] = []
        dropped_checks: list[str] = []
        rebuilt_indexes: list[str] = []
        dropped_indexes: list[str] = []
        altered_columns: list[str] = []
        added_uniques: list[str] = []
        dropped_uniques: list[str] = []
        renamed_constraints: list[str] = []
        added_foreign_keys: list[str] = []
        validated: list[str] = []
        renamed_columns: list[str] = []
        # Declared renames first, with the names derived from the old column:
        # the rest of the plan reads the table as renamed. RENAME rewrites no
        # row and carries every index and constraint over the column with it.
        for op in plan.rename_columns:
            try:
                await ddl(op.up_sql())
            except DatabaseError as exc:
                exc.add_note(f"repairing {table}: {op.up_sql()}")
                raise
            if isinstance(op, RenameColumn):
                renamed_columns.append(op.new_name)
            did(op.description())
        for op in plan.add_columns:
            # A duplicate means another process ran the same repair between our
            # introspection and our ALTER. The outcome we wanted — the column is
            # there — is the outcome we have, so the race is not an error. Only
            # the already-exists outcome is: every other failure (an undefined
            # type, a DEFAULT PostgreSQL will not parse, a missing privilege, a
            # lost connection) leaves no column, and swallowing it would report
            # a repaired schema the database does not hold.
            try:
                await ddl(op.up_sql())
            except DatabaseError as exc:
                if is_already_exists(exc):
                    continue
                raise
            added_columns.append(op.column)
            did(op.description())
        # Stale derived CHECKs come off before any column changes type: one
        # written over the old type (an int-valued enum's text values) cannot
        # survive the conversion, and dropping a CHECK only ever admits rows.
        for op in plan.drop_stale_checks:
            await ddl(op.up_sql())
            dropped_checks.append(op.name)
            did(op.description())
        refused = list(plan.refusals)
        recreated_views: list[str] = []
        # Columns whose conversion rows written since the plan refuse: they
        # keep their old type, so nothing written over the declared type (a
        # CHECK, a foreign key) goes on them in this repair.
        unconverted: set[str] = set()
        if plan.alter_columns:
            alterations = list(plan.alter_columns)
            async with db.transaction():
                if plan.column_row_checks:
                    # The lock every one of these ALTERs takes, taken first:
                    # from here to the commit no write lands, so rows counted
                    # now are the rows the ALTERs meet.
                    await ddl(f"LOCK TABLE {_qi(table)} IN ACCESS EXCLUSIVE MODE")
                for row_check in plan.column_row_checks:
                    if row_check.column in unconverted:
                        continue
                    rows, examples = await _offending_rows(
                        db, table, row_check.where_sql, plan.row_label_sql
                    )
                    if not rows:
                        continue
                    refused.append(
                        RepairRefusal(
                            table,
                            row_check.column,
                            row_check.reason,
                            rows=rows,
                            examples=examples,
                        )
                    )
                    if row_check.whole_column:
                        unconverted.add(row_check.column)
                        alterations = [
                            op for op in alterations if op.column != row_check.column
                        ]
                    else:
                        alterations = [
                            op
                            for op in alterations
                            if not (
                                isinstance(op, AlterColumnNullable)
                                and op.column == row_check.column
                                and not op.nullable
                            )
                        ]
                # A declared index that reads an enum column through its type
                # comes off before that column becomes text — PostgreSQL would
                # refuse to carry it across — and is built again as declared
                # (``rebuild_indexes``) in its own transaction below.
                for drop in plan.drop_before_conversion:
                    if drop.columns[0] in unconverted:
                        continue
                    await ddl(drop.up_sql())
                # A declared view reading a column converted here comes off
                # first (the deepest first) and is created again as declared
                # once the columns are (the shallowest first), in this same
                # transaction: never a moment without it.
                converted = {
                    op.column for op in alterations if isinstance(op, AlterColumnType)
                }
                cycled = [v for v in plan.cycle_views if v.columns & converted]
                for cycled_view in cycled:
                    await ddl(f"DROP VIEW IF EXISTS {_qi(cycled_view.view.name)}")
                for op in alterations:
                    try:
                        await ddl(op.up_sql())
                    except DatabaseError as exc:
                        exc.add_note(f"repairing {table}: {op.up_sql()}")
                        raise
                for cycled_view in reversed(cycled):
                    try:
                        await ddl(cycled_view.view.create_sql())
                    except DatabaseError as exc:
                        exc.add_note(
                            f"repairing {table}: creating view "
                            f"{cycled_view.view.name} again as declared after "
                            "the conversion of a column it reads"
                        )
                        raise
                    recreated_views.append(cycled_view.view.name)
            for op in alterations:
                altered_columns.append(op.description())
                did(op.description())
            for name in recreated_views:
                did(f"recreate view {name} around the conversion")
        # An index still built over a column whose conversion was withheld
        # here is left as it is: the declaration reads the declared type.
        kept_as_is = {
            drop.name
            for drop in plan.drop_before_conversion
            if drop.columns[0] in unconverted
        }

        async def refuse_shared_key(name: str, idx: Index, exc: DatabaseError) -> None:
            """A UNIQUE index refused by rows written since the plan: name
            them as the plan would have, and go on with the rest."""
            if not is_unique_violation(exc):
                raise exc
            shared, keys = await _shared_keys(
                db, table, _index_key_sql(idx), where_sql=idx.where
            )
            refused.append(
                RepairRefusal(table, name, _shared_key_reason(idx), shared, keys)
            )

        for op in plan.add_indexes:
            try:
                await ddl(op.up_sql())
            except DatabaseError as exc:
                if is_already_exists(exc):
                    continue
                if isinstance(op, CreateDeclaredIndex) and op.index.unique:
                    await refuse_shared_key(op.name, op.index, exc)
                    continue
                raise
            added_indexes.append(op.description())
            did(op.description())
        for op in plan.rebuild_indexes:
            if op.name in kept_as_is:
                continue
            # One transaction: a declaration existing rows refuse (a unique
            # index they violate) raises and leaves the old index in place,
            # never a table with neither.
            try:
                async with db.transaction():
                    for statement in op.statements():
                        try:
                            await ddl(statement)
                        except DatabaseError as exc:
                            exc.add_note(
                                f"rebuilding index {op.name} on {op.table} "
                                f"({op.reason}): {op.create_sql}"
                            )
                            raise
            except DatabaseError as exc:
                if not op.index.unique:
                    raise
                await refuse_shared_key(op.name, op.index, exc)
                continue
            rebuilt_indexes.append(op.name)
            did(op.description())
        for op in plan.drop_stale_indexes:
            await ddl(op.up_sql())
            dropped_indexes.append(op.name)
            did(op.description())
        set_storage: str | None = None
        if plan.set_storage is not None:
            for statement in plan.set_storage.drift.statements(_qi(table)):
                await ddl(statement)
            set_storage = plan.set_storage.description()
            did(set_storage)
        set_comments: str | None = None
        if plan.set_comments is not None:
            for statement in plan.set_comments.drift.statements():
                await ddl(statement)
            set_comments = plan.set_comments.description()
            did(set_comments)
        for op in plan.add_uniques:
            async with db.transaction():
                for statement in op.statements():
                    try:
                        await ddl(statement)
                    except DatabaseError as exc:
                        exc.add_note(f"repairing {table}: {statement}")
                        raise
            added_uniques.append(op.name)
            did(op.description())
        for op in plan.drop_stale_uniques:
            await ddl(op.up_sql())
            dropped_uniques.append(op.name)
            did(f"drop withdrawn unique {op.name}")
        for op in plan.rename_constraints:
            try:
                await ddl(op.up_sql())
            except DatabaseError as exc:
                exc.add_note(f"repairing {table}: {op.up_sql()}")
                raise
            renamed_constraints.append(op.new_name)
            did(op.description())
        for op in plan.add_foreign_keys:
            if op.column in unconverted:
                continue
            # Two steps, two transactions: the NOT VALID add takes a brief
            # lock and binds every write from then on; VALIDATE reads the rows
            # already there without blocking writes. A validation refused by a
            # row written since the plan was made leaves the key NOT VALID and
            # raises — the next repair sees it unvalidated and names the rows.
            async with db.transaction():
                for statement in op.add_statements():
                    try:
                        await ddl(statement)
                    except DatabaseError as exc:
                        exc.add_note(f"repairing {table}: {statement}")
                        raise
            try:
                await ddl(op.validate_sql())
            except DatabaseError as exc:
                exc.add_note(f"repairing {table}: {op.validate_sql()}")
                raise
            added_foreign_keys.append(op.name)
            did(op.description())
        refused_names = {refusal.subject for refusal in plan.refusals}

        async def validate_check(name: str, condition_sql: str) -> None:
            """VALIDATE a CHECK; rows that refuse it become a refusal, not a raise.

            The plan counted no offending rows, but a write between the plan
            and here can add one. PostgreSQL's refusal then names neither the
            count nor a row, and raising it would abandon the rest of this
            repair (and every table after it) half-applied; counting the rows
            and refusing by name leaves the constraint in place NOT VALID for
            the next repair to validate.
            """
            sql = f"ALTER TABLE {_qi(table)} VALIDATE CONSTRAINT {_qi(name)};"
            try:
                await ddl(sql)
            except DatabaseError as exc:
                if not is_row_constraint_violation(exc):
                    exc.add_note(f"repairing {table}: {sql}")
                    raise
                rows, examples = await _offending_rows(
                    db, table, f"({condition_sql}) IS FALSE", plan.row_label_sql
                )
                refused.append(
                    RepairRefusal(
                        table,
                        name,
                        "check constraint is in place NOT VALID; existing rows "
                        "violate it, so it cannot be validated",
                        rows=rows,
                        examples=examples,
                    )
                )
                return
            validated.append(name)
            did(f"Validate constraint {name} on {table}")

        for op in plan.validate_constraints:
            if op.condition_sql is not None:
                # Over a column whose conversion rows written since the plan
                # refused, the condition is in a type the column does not hold.
                if any(_qi(column) in op.condition_sql for column in unconverted):
                    continue
                await validate_check(op.name, op.condition_sql)
                continue
            try:
                await ddl(op.up_sql())
            except DatabaseError as exc:
                exc.add_note(f"repairing {table}: {op.up_sql()}")
                raise
            validated.append(op.name)
            did(op.description())
        # A declared exclusion the plan refused, or this apply could not add:
        # the one it replaces stays on (``AdditiveOps.stale_excludes``).
        excludes_missing = False
        for op in plan.add_checks:
            check = op.check
            if _check_reads_any(check, unconverted):
                if isinstance(check, CompiledExclude):
                    excludes_missing = True
                continue
            # A CHECK goes on NOT VALID — a brief lock, no scan, and nothing
            # the rows already there can refuse — and is validated in its own
            # statement; an EXCLUDE has no NOT VALID form and is added as
            # declared (the plan refused it over rows that violate it).
            sql = (
                add_check_not_valid_sql(check)
                if isinstance(check, CompiledCheck)
                else op.up_sql()
            )
            try:
                await ddl(sql)
            except DatabaseError as exc:
                if is_already_exists(exc):
                    continue
                if isinstance(check, CompiledExclude) and is_row_constraint_violation(
                    exc
                ):
                    found = await db.query_one(exclusion_violation_sql(check))
                    refused.append(
                        RepairRefusal(
                            table,
                            check.name,
                            "exclusion constraint declared; pairs of existing "
                            "rows violate it, so it is not added",
                            rows=0 if found is None else int(found["hyper_pairs"] or 0),
                            examples=()
                            if found is None or found["hyper_examples"] is None
                            else (str(found["hyper_examples"]),),
                        )
                    )
                    excludes_missing = True
                    continue
                exc.add_note(f"adding constraint to {check.table}: {check.clause()}")
                raise
            added_checks.append(check.name)
            did(op.description())
            if (
                isinstance(check, CompiledCheck)
                and check.validate
                and check.name not in refused_names
            ):
                await validate_check(check.name, check.condition_sql)
        if not excludes_missing:
            for op in plan.drop_stale_excludes:
                await ddl(op.up_sql())
                dropped_checks.append(op.name)
                did(op.description())
        # The guard after the checks: the no-self-parent CHECK it names is in
        # place by now. A replaced guard is dropped only once the new one is
        # installed, so the table is never without one.
        added_guards: list[str] = []
        for op in plan.add_guards:
            try:
                await ddl(op.guard.create_sql())
            except DatabaseError as exc:
                if is_already_exists(exc):
                    continue
                raise
            added_guards.append(op.guard.name)
            did(op.description())
        dropped_guards: list[str] = []
        for op in plan.drop_stale_guards:
            await ddl(op.up_sql())
            dropped_guards.append(op.name)
            did(op.description())
        # The row triggers in one transaction: a counter whose declaration
        # changed is installed and its predecessor dropped together, so no
        # child write in between is counted twice or not at all.
        added_triggers: list[str] = []
        dropped_triggers: list[str] = []
        if plan.add_triggers or plan.drop_stale_triggers:
            async with db.transaction():
                for op in plan.add_triggers:
                    try:
                        await ddl(op.trigger.create_sql())
                    except DatabaseError as exc:
                        exc.add_note(f"repairing {table}: {op.description()}")
                        raise
                for op in plan.drop_stale_triggers:
                    await ddl(op.up_sql())
            for op in plan.add_triggers:
                added_triggers.append(op.trigger.name)
                did(op.description())
            for op in plan.drop_stale_triggers:
                dropped_triggers.append(op.name)
                did(op.description())
        return TableRepair(
            table=plan.table,
            renamed_columns=tuple(renamed_columns),
            added_columns=tuple(added_columns),
            added_indexes=tuple(added_indexes),
            added_checks=tuple(added_checks),
            dropped_checks=tuple(dropped_checks),
            added_guards=tuple(added_guards),
            dropped_guards=tuple(dropped_guards),
            added_triggers=tuple(added_triggers),
            dropped_triggers=tuple(dropped_triggers),
            rebuilt_indexes=tuple(rebuilt_indexes),
            dropped_indexes=tuple(dropped_indexes),
            altered_columns=tuple(altered_columns),
            recreated_views=tuple(recreated_views),
            added_uniques=tuple(added_uniques),
            dropped_uniques=tuple(dropped_uniques),
            renamed_constraints=tuple(renamed_constraints),
            added_foreign_keys=tuple(added_foreign_keys),
            validated_constraints=tuple(validated),
            set_storage=set_storage,
            set_comments=set_comments,
            refused=tuple(refused),
        )

    @classmethod
    async def repair(cls, db, model_class, schema: str | None = None) -> TableRepair:
        """Plan and apply one table in one call; raises on a refusal."""
        (repair,) = await cls.repair_all(db, [model_class], schema=schema)
        return repair

    @classmethod
    async def repair_all(
        cls,
        db,
        model_classes: list[type],
        schema: str | None = None,
        views: tuple[SqlView, ...] | None = None,
    ) -> tuple[TableRepair, ...]:
        """Plan and apply a whole set of tables, then refuse by name what is left.

        Every table gets every change the repair makes; then, if any table
        differs from its model in a way the repair will not decide, each
        refusal is logged and :class:`SchemaRepairRefused` is raised naming
        them all. A startup that provisions through here therefore never
        serves from a table that is not its model's.

        Silent when there is nothing to do — a startup path that calls this for
        every table of a subsystem must not narrate a healthy database on every
        boot.
        """
        repairs: list[TableRepair] = []
        refused: list[RepairRefusal] = []
        for plan in await cls.plan_many(db, model_classes, schema=schema, views=views):
            if not plan.exists or not plan.has_drift:
                repairs.append(TableRepair(table=plan.table))
                continue
            repair = await cls.apply(db, plan)
            refused.extend(repair.refused)
            repairs.append(repair)
        for refusal in refused:
            logger.error("Schema repair refused: {refusal}", refusal=str(refusal))
        if refused:
            raise SchemaRepairRefused(tuple(refused))
        return tuple(repairs)


# ─── Provisioning ──────────────────────────────────────────────────────────────

#: Which of a set of names already name a relation in the current schema: the
#: test ``CREATE TABLE IF NOT EXISTS`` makes (any relation of the name in the
#: schema it creates into), asked of the catalog first.
_PRESENT_RELATIONS_SQL = (
    "SELECT c.relname FROM pg_catalog.pg_class c"
    " WHERE c.relname = ANY($1::text[]) AND c.relnamespace ="
    " (SELECT n.oid FROM pg_catalog.pg_namespace n WHERE n.nspname = current_schema())"
)


@dataclass(frozen=True, slots=True)
class ProvisionFailure:
    """A table whose statements PostgreSQL refused (or whose lock wait ran
    out), with the error that says why."""

    table: str
    error: DatabaseError | RuntimeError


async def provision_tables(
    db, model_classes: Sequence[type[Model]], *, keep_going: bool = False
) -> tuple[ProvisionFailure, ...]:
    """Bring a set of models' tables into the current schema, in the order an
    upgrade needs.

    A model's DDL is its CREATE TABLE and then the statements over its
    columns: indexes, triggers, guards, comments. On a table that does not
    exist yet they all hold together and run as one batch. On a table an
    older release created, ``CREATE TABLE IF NOT EXISTS`` does nothing, and
    an index over a column the model gained since then is refused — "column
    does not exist" — by a statement that ran before anything could add the
    column. So the work is done in phases:

    1. every table that is not in the schema is created whole
       (:func:`~hyperdjango.models.create_table_for_model`), in the order
       given — foreign-key targets first;
    2. every table that was already there is brought to its model by
       :meth:`SchemaRepairer.repair_all` (columns added, then their indexes
       and constraints; what only an operator can decide refused by name,
       raising :class:`SchemaRepairRefused`) — after phase 1, so a key the
       repair adds can reference a table that phase created;
    3. those tables' own statements run then, over columns that now exist:
       whatever the repair does not bring is brought here, and an index
       already in the catalog is not asked for at all, so a re-run on a
       current schema runs no DDL and locks nothing.

    With ``keep_going`` (``hyper setup``) a table whose statements are refused
    is recorded and the next one attempted, and the failures are returned
    (phases 2 and 3 do not run when phase 1 left a table uncreated: the repair
    would meet a set with a hole in it), and each table provisioned is logged
    as it is done; without it the first refusal propagates and a healthy
    database is provisioned silently.
    """
    models = list(model_classes)
    rows = await db.query_tuples(
        _PRESENT_RELATIONS_SQL, [m._meta.table for m in models]
    )
    present = frozenset(row[0] for row in rows)
    existing = [m for m in models if m._meta.table in present]
    failures: list[ProvisionFailure] = []

    async def run(model_cls: type[Model], outcome: str) -> None:
        table = model_cls._meta.table
        try:
            await create_table_for_model(model_cls, db=db)
        except (DatabaseError, RuntimeError) as exc:
            if not keep_going:
                raise
            failures.append(ProvisionFailure(table, exc))
            return
        if keep_going:
            logger.success("  {table} {outcome}", table=table, outcome=outcome)

    for model_cls in models:
        if model_cls._meta.table not in present:
            await run(model_cls, "created")
    if failures or not existing:
        return tuple(failures)
    await SchemaRepairer.repair_all(
        db, existing, views=model_schema_objects(models).views
    )
    for model_cls in existing:
        await run(model_cls, "matches its model")
    return tuple(failures)


# ─── Schema Differ ─────────────────────────────────────────────────────────────


class SchemaDiffer:
    """Compare Model definitions against live database schema.

    Produces a list of Operations that transform the DB to match models.
    """

    # Tables managed by the framework itself — never suggest dropping.
    #
    # This explicit set documents the known framework tables, but it is NOT
    # the primary guard: framework model modules are lazily imported, so a
    # module that hasn't been imported is absent from the model registry.
    # If we diffed only against the registry we'd emit `DROP TABLE ... CASCADE`
    # for LIVE framework tables (security log, metering, rate-limit rules,
    # tenants, the activity trail, object/field permissions, status events, ...) that
    # merely weren't imported this run. The `hyper_` prefix is reserved by the
    # framework, so `_is_system_table()` treats EVERY `hyper_*` table as
    # protected — auto-drop can never touch them regardless of import state.
    SYSTEM_TABLES = frozenset(
        {
            "hyper_migrations",
            "hyper_users",
            "hyper_groups",
            "hyper_permissions",
            "hyper_user_groups",
            "hyper_user_permissions",
            "hyper_group_permissions",
            "hyper_activity_events",
            "hyper_sessions",
            "hyper_security_log",
            "hyper_rate_limit_rules",
            "hyper_tenants",
            "hyper_status_events",
            "hyper_object_permissions",
            "hyper_permission_rules",
            "hyper_field_permissions",
        }
    )

    # All framework tables share the reserved `hyper_` prefix. Metering tables
    # (hyper_meter_*) and any future framework table are covered by the prefix
    # without needing to enumerate every name here.
    SYSTEM_TABLE_PREFIX = "hyper_"

    @classmethod
    def _is_system_table(cls, table_name: str) -> bool:
        """True if a table is framework-managed and must never be auto-dropped."""
        return table_name in cls.SYSTEM_TABLES or table_name.startswith(
            cls.SYSTEM_TABLE_PREFIX
        )

    @classmethod
    def diff(
        cls,
        models: list[ModelSchema],
        db_state: SchemaSnapshot,
        refusals: list[RepairRefusal] | None = None,
    ) -> list[Operation]:
        """Diff models against live DB state, return operations.

        ``refusals`` collects what no generated migration can do and only an
        operator can decide — an undeclared index that reads an enum column
        through its type — each named as the schema repair names it; the
        operations still describe the drift. ``makemigrations`` refuses to
        write a migration while there are any (:class:`MigrationRefused`).
        """
        ops: list[Operation] = []
        refused = refusals if refusals is not None else []
        declared_views: dict[str, SqlView] = {}
        for model in models:
            for view in model.views:
                declared_views.setdefault(view.name, view)

        model_tables = {m.table: m for m in models}

        # Collect all model-managed table names (including junction tables)
        all_model_tables = set(model_tables.keys())
        for m in models:
            all_model_tables.update(m2m["junction_table"] for m2m in m.m2m_tables)

        # 1. New tables (in models, not in DB) + their indexes.
        create_ops: list[CreateTable] = []
        new_table_index_ops: list[Operation] = []
        for table, model in model_tables.items():
            if table not in db_state.tables:
                create_ops.append(cls._create_table_op(model))
                # A freshly-created table has no secondary indexes yet, and the
                # column/constraint/index diff below only runs for tables ALREADY
                # in the DB. Diff the new table against an empty one so its
                # per-field indexes, pgvector ANN/HNSW indexes, and composite
                # Meta.indexes are emitted at initial deploy — otherwise a fresh
                # schema has no secondary indexes and a 2nd makemigrations
                # spuriously emits every CREATE INDEX.
                new_table_index_ops.extend(
                    cls._diff_indexes(model, DbTable(name=table))
                )
                # And its hierarchy guard, which needs the table to exist.
                if model.acyclic_guard is not None:
                    new_table_index_ops.append(
                        AddAcyclicGuard(guard=model.acyclic_guard)
                    )
                # And the row triggers its Meta declares. A counter's parent
                # table is created in this same run when it is new, and every
                # CreateTable precedes these.
                new_table_index_ops.extend(
                    AddTableTrigger(trigger=trigger) for trigger in model.triggers
                )
                # An unlogged table's own sequences, logged (see
                # SetSequencesLogged).
                if model.unlogged:
                    new_table_index_ops.append(SetSequencesLogged(table=table))

        # 2. New junction tables (M2M).
        for model in models:
            for m2m in model.m2m_tables:
                jt = m2m["junction_table"]
                if jt not in db_state.tables:
                    create_ops.append(
                        CreateTable(
                            table=jt,
                            columns=[
                                ModelColumn(
                                    name=m2m["source_col"],
                                    type_sql="INTEGER",
                                    nullable=False,
                                    is_pk=False,
                                    is_auto=False,
                                    is_unique=False,
                                    has_index=False,
                                    default_sql=None,
                                    foreign_key=m2m["source_table"],
                                ),
                                ModelColumn(
                                    name=m2m["target_col"],
                                    type_sql="INTEGER",
                                    nullable=False,
                                    is_pk=False,
                                    is_auto=False,
                                    is_unique=False,
                                    has_index=False,
                                    default_sql=None,
                                    foreign_key=m2m["target_table"],
                                ),
                            ],
                            constraints=[
                                f"PRIMARY KEY ({m2m['source_col']}, {m2m['target_col']})",
                            ],
                        )
                    )

        # Order CreateTable ops so a table is never created before a table it
        # REFERENCES via an inline FK. FK cycles (mutual FKs, forward references,
        # or a model defined before its target) are broken into deferred
        # AddConstraint ops emitted once every table exists.
        ordered_creates, deferred_fks = cls._order_creates(create_ops)
        ops.extend(ordered_creates)
        ops.extend(deferred_fks)
        ops.extend(new_table_index_ops)

        # 3. Tables in DB but not in models — suggest DROP (skip system tables).
        # Never auto-drop framework `hyper_*` tables: with lazy model imports
        # they may simply be absent from the registry this run.
        for table_name in db_state.tables:
            if table_name not in all_model_tables and not cls._is_system_table(
                table_name
            ):
                ops.append(DropTable(table=table_name))

        # 4. Column-level diffs (for tables in both models and DB)
        for table, model in model_tables.items():
            db_table = db_state.tables.get(table)
            if db_table is None:
                continue  # Already handled as new table
            # The renames the model declares run first, and everything after
            # them is diffed against the table as renamed — as the schema
            # repair does it.
            renames = declared_renames(model, db_table)
            ops.extend(renames)
            db_table = renamed_table(db_table, renames)

            # A CHECK the model no longer declares is dropped BEFORE the
            # columns change: a column converted to another type (an int-valued
            # enum's text column becoming an integer) cannot carry a CHECK
            # written over its old type — PostgreSQL rewrites the constraint
            # with the column and refuses ``integer = text``. Dropping a CHECK
            # only ever admits rows, so doing it first changes nothing else.
            live_check_names = {c.name for c in db_table.get_check_constraints()}
            constraint_ops = cls._diff_constraints(model, db_table)
            check_drops = [
                op
                for op in constraint_ops
                if isinstance(op, DropConstraint) and op.name in live_check_names
            ]
            ops.extend(check_drops)
            column_ops = cls._diff_columns(
                model,
                db_table,
                stale_checks=frozenset(op.name for op in check_drops),
                views=declared_views,
                refusals=refused,
            )
            ops.extend(column_ops)
            ops.extend(op for op in constraint_ops if op not in check_drops)
            # A declared index the conversion of an enum column drops first is
            # created again as declared, once the column is text.
            dropped = {op.name for op in column_ops if isinstance(op, DropIndex)}
            ops.extend(
                cls._diff_indexes(
                    model,
                    replace(
                        db_table,
                        indexes=[i for i in db_table.indexes if i.name not in dropped],
                    ),
                )
            )
            guards, stale_guards = cls._diff_guards(model, db_table)
            ops.extend(guards)
            ops.extend(stale_guards)
            triggers, stale_triggers = cls._diff_triggers(model, db_table)
            ops.extend(triggers)
            ops.extend(stale_triggers)
            storage = cls._diff_storage(model, db_table)
            if storage is not None:
                ops.append(storage)
            comments = cls._diff_comments(model, db_table)
            if comments is not None:
                ops.append(comments)

        return ops

    @staticmethod
    def _diff_comments(model: ModelSchema, db_table: DbTable) -> SetComments | None:
        """The COMMENTs that bring the table's documentation to the model's,
        or None when they agree. A comment the model does not declare is left
        as it is (see ``hyperdjango.table_comments``)."""
        if model.comments is None:
            return None
        live_columns = db_table.column_comments
        drift = model.comments.drift(db_table.comment, live_columns)
        if drift.empty:
            return None
        return SetComments(
            drift=drift,
            previous_table=db_table.comment,
            previous_columns=frozendict(
                {name: live_columns[name] for name in drift.column_comments}
            ),
        )

    @staticmethod
    def _diff_storage(
        model: ModelSchema, db_table: DbTable
    ) -> AlterTableStorage | None:
        """The ALTER that brings the table's storage parameters to the
        model's ``Meta.storage``, or None when they agree. A model that
        declares none manages none (see ``hyperdjango.table_storage``)."""
        live = db_table.storage_options
        drift = storage_drift(model.storage, live)
        if drift.empty:
            return None
        return AlterTableStorage(table=model.table, drift=drift, previous=live)

    @classmethod
    def _order_creates(
        cls, create_ops: list[CreateTable]
    ) -> tuple[list[CreateTable], list[Operation]]:
        """Topologically sort CreateTable ops by inline-FK dependency.

        Returns ``(ordered_creates, deferred_constraints)``. A table is emitted
        only after every table it FKs *that is also being created this run* has
        been emitted (references to pre-existing tables impose no ordering). An
        FK cycle — mutual FKs, or a forward reference to a table created later —
        is broken by stripping the offending inline ``REFERENCES`` off the
        CreateTable and re-adding it as an ``AddConstraint`` after all tables
        exist, so ``relation "..." does not exist`` can never occur.
        """
        creating = {op.table for op in create_ops}

        def unmet_deps(op: CreateTable, done: set[str]) -> set[str]:
            return {
                col.foreign_key
                for col in op.columns
                if col.foreign_key
                and col.foreign_key in creating
                and col.foreign_key != op.table  # self-FK is valid inline
                and col.foreign_key not in done
            }

        ordered: list[CreateTable] = []
        deferred: list[Operation] = []
        emitted: set[str] = set()
        remaining = list(create_ops)  # stable order for determinism

        while remaining:
            by_table = {op.table: op for op in remaining}
            try:
                # Waves of the tables whose FKs are all met, each in the
                # listed order (graphorder.levels).
                waves = graphorder.levels(
                    {op.table: unmet_deps(op, emitted) for op in remaining}
                )
            except GraphCycle as found:
                # Every table that could be placed goes first; then the
                # cycle is broken at the first table left: every FK it still
                # has to a table not yet emitted is deferred.
                for table in found.placed:
                    ordered.append(by_table[table])
                    emitted.add(table)
                op = by_table[found.unplaced[0]]
                remaining = [by_table[table] for table in found.unplaced[1:]]
            else:
                for wave in waves:
                    for table in wave:
                        ordered.append(by_table[table])
                        emitted.add(table)
                break
            new_cols: list[ModelColumn] = []
            for col in op.columns:
                if (
                    col.foreign_key
                    and col.foreign_key in creating
                    and col.foreign_key != op.table
                    and col.foreign_key not in emitted
                ):
                    deferred.append(
                        AddConstraint(
                            table=op.table,
                            name=foreign_key_name(op.table, col.name, col.fk_scope),
                            sql_clause=foreign_key_clause_of(col),
                        )
                    )
                    new_cols.append(replace(col, foreign_key=None, fk_scope=None))
                else:
                    new_cols.append(col)
            op.columns = new_cols
            ordered.append(op)
            emitted.add(op.table)

        return ordered, deferred

    @classmethod
    def _create_table_op(cls, model: ModelSchema) -> CreateTable:
        """Build CreateTable operation from ModelSchema.

        Composite ``Meta.unique_together`` constraints are emitted inline as
        table-level ``UNIQUE (...)`` clauses so a fresh table gets them at
        creation. Per-column UNIQUE/FK are already emitted per-column by
        ``CreateTable.up_sql`` (so ``_diff_constraints`` is intentionally NOT
        run for new tables — that would double them).
        """
        constraints = [
            unique_clause(ut, tuple(ut) not in model.nulls_not_distinct)
            for ut in model.unique_together
        ]
        constraints.extend(check.clause() for check in model.checks)
        extensions: list[str] = []
        for check in model.checks:
            if isinstance(check, CompiledExclude):
                extensions.extend(e for e in check.extensions if e not in extensions)
        return CreateTable(
            table=model.table,
            columns=list(model.columns.values()),
            constraints=constraints,
            extensions=extensions,
            unlogged=model.unlogged,
            storage=model.storage,
            comments=model.comments,
        )

    @classmethod
    def _add_column_op(
        cls, model: ModelSchema, col_name: str, model_col: ModelColumn
    ) -> AddColumn:
        """The one way a missing column becomes an ``ALTER TABLE ADD COLUMN``.

        Both callers — the full model/DB diff and the additive single-table
        repair — go through here, so a column added by a repair is the same
        column, with the same type, nullability, default and FK action, as the
        one ``makemigrations`` would have written. Two constructions would have
        drifted apart the first time one of them learned something.
        """
        return AddColumn(
            table=model.table,
            column=col_name,
            type_sql=model_col.type_sql,
            nullable=model_col.nullable or model_col.is_pk,
            default_sql=model_col.default_sql,
            foreign_key=model_col.foreign_key,
            on_delete=model_col.on_delete,
            fk_scope=model_col.fk_scope,
        )

    @classmethod
    def additive_ops(cls, model: ModelSchema, db_table: DbTable) -> AdditiveOps:
        """Only what this live table is MISSING relative to its model.

        Two kinds of change, both of which leave every existing row exactly as
        it was: a column the model declares and the table lacks, and an index
        the model declares and the table lacks. Nothing else. A column the
        table has and the model does not, a column whose type or nullability
        drifted, a constraint — none of them appear here, because removing or
        rewriting data is a decision an operator makes through
        ``makemigrations``, never one a startup path makes on its own.

        This deliberately does NOT route through :meth:`_diff_columns`, which
        drops what the model no longer declares. Missing here means missing by
        name, on the table as the model's declared renames leave it
        (:func:`renamed_table`); a rename the model does not declare is the
        repair's refusal (:func:`undeclared_rename_candidates`), never a guess.

        ``_diff_indexes`` is reused whole because it is already additive by
        construction — it only ever emits index creations, never a drop.
        """
        columns = tuple(
            cls._add_column_op(model, name, col)
            for name, col in model.columns.items()
            if name not in db_table.columns
        )
        live_checks = {c.name: c for c in db_table.get_check_constraints()}
        declared = {check.name for check in model.checks}
        checks = tuple(
            AddCheckConstraint(check=check)
            for check in model.checks
            if check.name not in live_checks
        )
        stale = tuple(
            DropConstraint(
                table=model.table, name=name, sql_clause=live.definition or ""
            )
            for name, live in live_checks.items()
            if name not in declared and is_derived_check_name(name)
        )
        stale_excludes = tuple(op for op in stale if is_derived_exclude_name(op.name))
        stale = tuple(op for op in stale if not is_derived_exclude_name(op.name))
        guards, stale_guards = cls._diff_guards(model, db_table)
        triggers, stale_triggers = cls._diff_triggers(model, db_table)
        rebuilds, probes = cls._declared_index_drift(model, db_table)
        return AdditiveOps(
            columns=columns,
            indexes=tuple(cls._diff_indexes(model, db_table)),
            checks=checks,
            stale_checks=stale,
            stale_excludes=stale_excludes,
            guards=guards,
            stale_guards=stale_guards,
            triggers=triggers,
            stale_triggers=stale_triggers,
            rebuild_indexes=rebuilds,
            index_probes=probes,
            stale_indexes=cls._withdrawn_field_indexes(model, db_table),
            storage=cls._diff_storage(model, db_table),
            comments=cls._diff_comments(model, db_table),
        )

    @staticmethod
    def _declared_index_drift(
        model: ModelSchema, db_table: DbTable
    ) -> tuple[tuple[RebuildIndex, ...], tuple[IndexProbe, ...]]:
        """Declared indexes present by name whose definition is not the model's.

        What the catalog states structurally — uniqueness, access method, key
        and INCLUDE columns in order, ASC/DESC, whether there is a predicate —
        is compared here. When those agree and either side carries text the
        catalog deparses (a predicate, an expression, an operator class,
        storage parameters), the index becomes a probe for PostgreSQL to
        settle (:func:`_deparse_declared_indexes`). An index read from a JSON
        snapshot carries no definition and is not compared at all.
        """
        live_by_name = {index.name: index for index in db_table.indexes}
        rebuilds: list[RebuildIndex] = []
        probes: list[IndexProbe] = []
        for idx in model.meta_indexes:
            name = _index_ddl_name(model.table, idx)
            live = live_by_name.get(name)
            if live is None or live.definition is None:
                continue
            reason = _structural_index_difference(idx, live)
            if reason is not None:
                rebuilds.append(_rebuild(model.table, idx, live.definition, reason))
                continue
            if (
                idx.where
                or idx.expressions
                or idx.opclasses
                or idx.params
                or live.predicate is not None
                or live.has_expressions
            ):
                probes.append(IndexProbe(name=name, index=idx, live=live))
        return tuple(rebuilds), tuple(probes)

    @staticmethod
    def _withdrawn_field_indexes(
        model: ModelSchema, db_table: DbTable
    ) -> tuple[DropIndex, ...]:
        """Per-field indexes the framework made that the model no longer declares.

        ``index=True`` creates ``idx_<table>_<column>`` and nothing else in the
        framework uses that name, so a live index of exactly that name and
        shape — one plain btree key column, not unique, not partial — on a
        column whose field no longer says ``index=True`` is one the model
        withdrew. A ``Meta.indexes`` entry under the same name is the model's
        and is never touched here.
        """
        declared_names = {
            _index_ddl_name(model.table, idx) for idx in model.meta_indexes
        }
        drops: list[DropIndex] = []
        for index in db_table.indexes:
            if index.definition is None or index.name in declared_names:
                continue
            for column, model_col in model.columns.items():
                if model_col.has_index or index.name != f"idx_{model.table}_{column}":
                    continue
                if (
                    index.columns == [column]
                    and index.key_count == 1
                    and not index.unique
                    and index.predicate is None
                    and not index.has_expressions
                    and index.method == "btree"
                ):
                    drops.append(
                        DropIndex(name=index.name, table=model.table, columns=[column])
                    )
        return tuple(drops)

    @classmethod
    def _diff_guards(
        cls, model: ModelSchema, db_table: DbTable
    ) -> tuple[tuple[AddAcyclicGuard, ...], tuple[DropAcyclicGuard, ...]]:
        """The hierarchy guard to install, and the guard triggers to drop.

        Matched by name, as a derived CHECK is: the name carries a digest of
        the guard's whole body, so a live guard with another name is one the
        model no longer declares — dropped, after the current one is added.
        Only triggers with a guard's name shape are ever dropped; any other
        trigger on the table is not the model's to manage here.
        """
        guard = model.acyclic_guard
        declared = guard.name if guard is not None else None
        add = (
            (AddAcyclicGuard(guard=guard),)
            if guard is not None and declared not in db_table.triggers
            else ()
        )
        stale = tuple(
            DropAcyclicGuard(table=model.table, name=name)
            for name in db_table.triggers
            if name != declared and is_acyclic_guard_name(name)
        )
        return add, stale

    @staticmethod
    def _diff_triggers(
        model: ModelSchema, db_table: DbTable
    ) -> tuple[tuple[AddTableTrigger, ...], tuple[DropTableTrigger, ...]]:
        """The declared row triggers to install, and the framework ones to drop.

        Matched by name: a trigger's name carries a digest of its whole
        definition, so a live framework trigger whose name the model does not
        declare is one it no longer declares in that form — a removed counter,
        a changed condition, a table no longer append-only. Only triggers
        whose name has a framework trigger's shape are ever dropped.
        """
        declared = {trigger.name for trigger in model.triggers}
        add = tuple(
            AddTableTrigger(trigger=trigger)
            for trigger in model.triggers
            if trigger.name not in db_table.triggers
        )
        stale = tuple(
            DropTableTrigger(table=model.table, name=name)
            for name in db_table.triggers
            if name not in declared and is_framework_trigger_name(model.table, name)
        )
        return add, stale

    @classmethod
    def _diff_columns(
        cls,
        model: ModelSchema,
        db_table: DbTable,
        *,
        stale_checks: frozenset[str] = frozenset(),
        views: Mapping[str, SqlView] = frozendict(),
        refusals: list[RepairRefusal] | None = None,
    ) -> list[Operation]:
        """Diff columns between model and DB table.

        A declared view (``views``, from ``Meta.views``) reading a column whose
        type changes is dropped before the table's conversions and created
        again as declared after them; an undeclared one is a refusal in
        ``refusals`` (:func:`_view_dependents`).

        A column a PostgreSQL enum type (an older release's) converts to the
        text the model declares as the schema repair converts it
        (:func:`enum_column_conversion`), a declared index comparing it with
        a label of the enum dropped before the conversion (``diff`` creates
        it again as declared); an undeclared one is a refusal in
        ``refusals`` (:func:`_enum_dependents`). ``stale_checks`` names the
        CHECKs ``diff`` drops before the columns change.
        """
        ops = []
        refused = refusals if refusals is not None else []

        added = {
            name: col
            for name, col in model.columns.items()
            if name not in db_table.columns
        }
        dropped = {
            name: col
            for name, col in db_table.columns.items()
            if name not in model.columns
        }

        # A rename is read only from the model's declaration
        # (``Field(renamed_from=...)``, applied by ``diff`` before this runs):
        # an undeclared column beside a missing one may be a rename (with or
        # without a change of type) or a column withdrawn while another is
        # added, and nothing here can tell which. The DROP + ADD the model
        # states is written, and the drop's safety warning names the
        # declaration that would keep the rows (the schema repair refuses the
        # same shape).
        guessed = undeclared_rename_candidates(model, db_table)

        # New columns (in model, not in DB)
        for col_name, model_col in added.items():
            ops.append(cls._add_column_op(model, col_name, model_col))

        # Dropped columns (in DB, not in model) — an explicit field removal.
        for col_name, db_col in dropped.items():
            ops.append(
                DropColumn(
                    table=model.table,
                    column=col_name,
                    type_sql=db_col.type_display,
                    nullable=db_col.nullable,
                    default_sql=db_col.default_expr,
                    rename_candidates=guessed.new if guessed is not None else (),
                )
            )

        # Changed columns (in both, different types/nullability/default).
        # A declared view reading a column whose type changes comes off before
        # the table's conversions (the deepest first) and goes on again as
        # declared after them — as the schema repair does it.
        changes = cls.changed_columns(model, db_table)
        meeting: list[CycledView] = []
        for change in changes:
            if change.new_type is None:
                continue
            over = _view_dependents(
                model.table,
                db_table,
                change.column,
                f"is {_live_type(change.live)}, declared {change.new_type}",
                views,
                refused,
            )
            meeting.extend(over or ())
        around = _merge_cycled(meeting)
        ops.extend(DropDeclaredView(view=cycled.view) for cycled in around)
        for change in changes:
            # A DEFAULT is an expression of the column's OLD type, and
            # PostgreSQL will not carry one across a conversion it cannot cast
            # (a text '20' onto an integer column): it comes off before the
            # type changes and the model's goes on after — as the schema
            # repair does it.
            reset_default = change.new_type is not None and change.live.has_default
            if reset_default:
                ops.append(
                    AlterColumnDefault(
                        table=model.table,
                        column=change.column,
                        new_default=None,
                        old_default=change.live.default_expr,
                    )
                )
            # Loosened before the conversion, as the repair does it: an empty
            # text converts to NULL, which the old NOT NULL would refuse.
            if change.nullable is True:
                ops.append(
                    AlterColumnNullable(
                        table=model.table, column=change.column, nullable=True
                    )
                )
            enum_type = change.live.enum_type
            if change.new_type is not None and enum_type is not None:
                held = _enum_dependents(
                    model, db_table, change.column, enum_type, stale_checks, refused
                )
                ops.extend(held or ())
            if change.new_type is not None:
                ops.append(
                    AlterColumnType(
                        table=model.table,
                        column=change.column,
                        old_type=change.live.type_display
                        if enum_type is None
                        else enum_type,
                        new_type=change.new_type,
                        enum_type=enum_type,
                    )
                )
            if change.nullable is False:
                ops.append(
                    AlterColumnNullable(
                        table=model.table,
                        column=change.column,
                        nullable=change.nullable,
                    )
                )
            if reset_default:
                if change.model.default_sql is not None:
                    ops.append(
                        AlterColumnDefault(
                            table=model.table,
                            column=change.column,
                            new_default=change.model.default_sql,
                            old_default=None,
                        )
                    )
            elif change.default_differs:
                ops.append(
                    AlterColumnDefault(
                        table=model.table,
                        column=change.column,
                        new_default=change.model.default_sql,
                        old_default=change.live.default_expr,
                    )
                )
        ops.extend(CreateDeclaredView(view=cycled.view) for cycled in reversed(around))

        return ops

    @staticmethod
    def changed_columns(model: ModelSchema, db_table: DbTable) -> list[ColumnChange]:
        """Columns present on both sides whose type, nullability or default differ.

        The one statement of what "this column drifted" means, read by the
        migration differ and by the schema repair alike. An identity column is
        compared as the integer it is (its default is the sequence), and a
        primary key's nullability and default belong to PRIMARY KEY and the
        sequence, so neither is compared.
        """
        changes: list[ColumnChange] = []
        for col_name, model_col in model.columns.items():
            db_col = db_table.columns.get(col_name)
            if db_col is None:
                continue
            model_type = model_col.type_sql
            if model_col.is_auto:
                # SERIAL columns show as INTEGER in DB with nextval default
                if db_col.is_serial:
                    continue
                model_type = "INTEGER"
            new_type = (
                None
                if _types_equivalent(model_type, db_col.type_display)
                else model_type
            )
            managed = not model_col.is_pk and not model_col.is_auto
            nullable = (
                model_col.nullable
                if managed and model_col.nullable != db_col.nullable
                else None
            )
            default_differs = managed and _normalize_default(
                model_col.default_sql
            ) != _normalize_default(db_col.default_expr)
            if new_type is None and nullable is None and not default_differs:
                continue
            changes.append(
                ColumnChange(
                    column=col_name,
                    model=model_col,
                    live=db_col,
                    new_type=new_type,
                    nullable=nullable,
                    default_differs=default_differs,
                )
            )
        return changes

    @classmethod
    def _diff_constraints(
        cls, model: ModelSchema, db_table: DbTable
    ) -> list[Operation]:
        """Diff constraints between model and DB table."""
        ops = []

        # Check FK constraints. Only add an FK for a column that ALREADY exists
        # in the DB: a newly-added FK column is created WITH its inline
        # REFERENCES by the AddColumn in _diff_columns (and a brand-new table
        # gets it inline from CreateTable), so emitting an AddConstraint here
        # too would create a SECOND identical FK on the same column.
        existing_fks = {
            tuple(c.columns): c for c in db_table.constraints if c.type == "f"
        }
        for col_name, model_col in model.columns.items():
            if not model_col.foreign_key or col_name not in db_table.columns:
                continue
            clause = foreign_key_clause_of(model_col)
            constraint_name = foreign_key_name(
                model.table, col_name, model_col.fk_scope
            )
            existing = existing_fks.get(model_col.fk_columns())
            # A key keyed with the row scope supersedes the single-column key
            # an older release created on the column: replaced, so the column
            # is never without one and never carries both.
            superseded = (
                existing_fks.get((col_name,))
                if model_col.fk_scope is not None
                else None
            )
            if existing is None:
                if superseded is not None:
                    ops.append(DropConstraint(table=model.table, name=superseded.name))
                ops.append(
                    AddConstraint(
                        table=model.table, name=constraint_name, sql_clause=clause
                    )
                )
            elif foreign_key_action_drifts(model_col, existing):
                # ON DELETE action drift, but only when the model EXPLICITLY
                # specifies on_delete — an unspecified (None) model FK does not
                # manage the action, so it must not churn a DB FK that has one.
                # PostgreSQL has no ALTER for an FK action, so drop + re-add.
                # A key under the legacy name comes back under the current one.
                legacy = existing.name == legacy_foreign_key_name(model.table, col_name)
                ops.append(DropConstraint(table=model.table, name=existing.name))
                ops.append(
                    AddConstraint(
                        table=model.table,
                        name=constraint_name if legacy else existing.name,
                        sql_clause=clause,
                    )
                )
            elif existing.name != constraint_name and (
                existing.name == legacy_foreign_key_name(model.table, col_name)
            ):
                # The name makemigrations once gave a foreign key; every
                # producer now gives PostgreSQL's, so it is renamed to it.
                ops.append(
                    RenameConstraint(
                        table=model.table,
                        name=existing.name,
                        new_name=constraint_name,
                    )
                )

        # Check UNIQUE constraints (not on PK columns)
        # A column's UNIQUE and each Meta.unique_together, under the one name
        # every producer gives a UNIQUE constraint (PostgreSQL's, which a fresh
        # table's inline UNIQUE carries). Introspection surfaces them as `u`
        # constraints keyed by their column tuple (in declared order), so a
        # re-run recognises them and stays idempotent; one found under the
        # name makemigrations once wrote is renamed to it.
        existing_uniques = {
            tuple(c.columns): c for c in db_table.constraints if c.type == "u"
        }
        # A live key whose NULL rule is not the declared one is dropped and
        # re-added under the same name, the drop first.
        for col_key, nulls_distinct in model.declared_uniques():
            constraint_name = unique_constraint_name(model.table, col_key)
            existing = existing_uniques.get(col_key)
            if existing is not None and existing.nulls_distinct != nulls_distinct:
                ops.append(
                    DropConstraint(
                        table=model.table,
                        name=existing.name,
                        sql_clause=unique_clause(col_key, existing.nulls_distinct),
                    )
                )
                existing = None
            if existing is None:
                ops.append(
                    AddConstraint(
                        table=model.table,
                        name=constraint_name,
                        sql_clause=unique_clause(col_key, nulls_distinct),
                    )
                )
            elif existing.name != constraint_name and (
                existing.name == legacy_unique_constraint_name(model.table, col_key)
            ):
                ops.append(
                    RenameConstraint(
                        table=model.table,
                        name=existing.name,
                        new_name=constraint_name,
                    )
                )

        # CHECK constraints, matched by name. A declared check the table lacks
        # is added; a CHECK on the table the model does not declare is dropped
        # (with its definition, so the migration can be reversed) — including a
        # derived enum check whose enum changed, since the new member set is a
        # new name. The drop comes first so a renamed check never runs both.
        live_checks = {c.name: c for c in db_table.get_check_constraints()}
        declared = {check.name for check in model.checks}
        for name, live in live_checks.items():
            if name not in declared:
                ops.append(
                    DropConstraint(
                        table=model.table,
                        name=name,
                        sql_clause=live.definition or "",
                    )
                )
        for check in model.checks:
            if check.name not in live_checks:
                ops.append(AddCheckConstraint(check=check))

        return ops

    @classmethod
    def _diff_indexes(cls, model: ModelSchema, db_table: DbTable) -> list[Operation]:
        """Diff indexes between model and DB table."""
        ops = []

        existing_indexes = {tuple(i.columns): i for i in db_table.indexes}

        for col_name, model_col in model.columns.items():
            if model_col.has_index:
                col_key = (col_name,)
                if col_key not in existing_indexes:
                    # Check if this is a vector column — use vector index instead
                    if model_col.type_sql.startswith("vector("):
                        # A vector column's type comes from a VectorField and
                        # nothing else, so its declaration is a FieldInfo; the
                        # isinstance says so rather than leaving a plain default
                        # value to be asked for vector attributes it has none of.
                        declaration = (
                            _declared_column(model._model, col_name)
                            if model._model
                            else None
                        )
                        if not isinstance(declaration, FieldInfo):
                            declaration = None
                        idx_type = (
                            declaration.vector_index_type
                            if declaration is not None and declaration.vector_index_type
                            else "hnsw"
                        )
                        idx_ops = (
                            declaration.vector_index_ops
                            if declaration is not None and declaration.vector_index_ops
                            else "vector_cosine_ops"
                        )
                        ops.append(
                            CreateVectorIndex(
                                table=model.table,
                                column=col_name,
                                index_type=idx_type,
                                index_ops=idx_ops,
                            )
                        )
                    else:
                        idx_name = f"idx_{model.table}_{col_name}"
                        ops.append(
                            CreateIndex(
                                table=model.table,
                                name=idx_name,
                                columns=[col_name],
                            )
                        )

        # Composite / partial / GIN / expression indexes from Meta.indexes.
        # Matched by generated index NAME against existing (non-constraint)
        # indexes so re-runs are idempotent; the rich DDL (INCLUDE / WITH /
        # WHERE / opclasses / expressions) is produced by models.py's single
        # source of truth rather than re-implemented here.
        if model.meta_indexes:
            existing_index_names = {i.name for i in db_table.indexes}
            for idx in model.meta_indexes:
                if _index_ddl_name(model.table, idx) in existing_index_names:
                    continue
                ops.append(CreateDeclaredIndex(table=model.table, index=idx))

        return ops


# ─── Migration State Manager ──────────────────────────────────────────────────


class MigrationStateManager:
    """Track applied migrations in hyper_migrations table."""

    TABLE_SQL = (
        "CREATE TABLE IF NOT EXISTS hyper_migrations ("
        "  id SERIAL PRIMARY KEY,"
        "  name TEXT NOT NULL UNIQUE,"
        "  applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
        "  checksum TEXT DEFAULT ''"
        ")"
    )

    @staticmethod
    async def ensure_table(db):
        """Create hyper_migrations table if it doesn't exist."""
        await db.execute(MigrationStateManager.TABLE_SQL)

    @staticmethod
    async def get_applied(db) -> set[str]:
        """Get set of applied migration names."""
        try:
            rows = await db.query("SELECT name FROM hyper_migrations ORDER BY id")
            return {r["name"] for r in rows}
        # blind-except: the hyper_migrations state table may not exist yet on first run; an unreadable/absent table means nothing has been applied.
        except Exception:
            return set()

    @staticmethod
    async def get_applied_ordered(db) -> list[dict]:
        """Get applied migrations in order."""
        try:
            return await db.query(
                "SELECT name, applied_at, checksum FROM hyper_migrations ORDER BY id"
            )
        # blind-except: the hyper_migrations state table may not exist yet on first run; an unreadable/absent table means nothing has been applied.
        except Exception:
            return []

    @staticmethod
    async def record_applied(db, name: str, checksum: str = ""):
        """Record a migration as applied."""
        await db.execute(
            "INSERT INTO hyper_migrations (name, checksum) VALUES ($1, $2)",
            name,
            checksum,
        )

    @staticmethod
    async def record_unapplied(db, name: str):
        """Remove a migration from applied set."""
        await db.execute(
            "DELETE FROM hyper_migrations WHERE name = $1",
            name,
        )


# ─── Deployment Safety Analyzer ───────────────────────────────────────────────


class SafetyAnalyzer:
    """Analyze operations for production deployment safety."""

    @staticmethod
    async def analyze(ops: list[Operation], db=None) -> list[dict]:
        """Analyze operations and return safety report."""
        reports = []
        for op in ops:
            row_count = None
            if db and hasattr(op, "table"):
                try:
                    result = await db.query_val(
                        "SELECT reltuples::bigint FROM pg_class "
                        "WHERE oid = to_regclass(quote_ident($1))",
                        op.table,
                    )
                    row_count = result if result and result > 0 else None
                # blind-except: reltuples is a best-effort planner statistic used only to size safety warnings; if pg_class is unreadable leave row_count None.
                except Exception:
                    pass

            warnings = op.safety_warnings(row_count)
            if warnings:
                reports.append(
                    {
                        "operation": op.description(),
                        "warnings": warnings,
                        "row_count": row_count,
                    }
                )
        return reports


# ─── Migration File Manager ───────────────────────────────────────────────────


class MigrationFileManager:
    """Manage migration SQL files on disk."""

    def __init__(self, migrations_dir: str = "migrations"):
        self.dir = Path(migrations_dir)

    def ensure_dir(self):
        self.dir.mkdir(exist_ok=True)
        (self.dir / "snapshots").mkdir(exist_ok=True)

    def next_number(self) -> int:
        """Get next migration number."""
        existing = sorted(self.dir.glob("*.sql"))
        if not existing:
            return 1
        last = existing[-1].stem
        try:
            return int(last.split("_")[0]) + 1
        except ValueError, IndexError:
            return len(existing) + 1

    def write_migration(self, number: int, name: str, ops: list[Operation]) -> Path:
        """Write a migration SQL file."""
        self.ensure_dir()

        timestamp = time.strftime("%Y%m%d_%H%M%S")
        filename = f"{number:04d}_{name}_{timestamp}.sql"
        filepath = self.dir / filename

        lines = [
            f"-- Migration {number:04d}: {name}",
            f"-- Generated at {time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"-- Operations: {len(ops)}",
            "",
            "-- UP",
        ]

        for op in ops:
            lines.append(f"-- {op.description()}")
            lines.append(op.up_sql())
            lines.append("")

        lines.append("-- DOWN")
        for op in reversed(ops):
            lines.append(f"-- Reverse: {op.description()}")
            lines.append(op.down_sql())
            lines.append("")

        filepath.write_text("\n".join(lines))
        return filepath

    def list_migrations(self) -> list[Path]:
        """List all migration files in order."""
        if not self.dir.exists():
            return []
        return sorted(self.dir.glob("*.sql"))

    def migration_is_atomic(
        self, filepath: Path, up_stmts: list[str] | None = None
    ) -> bool:
        """Whether a migration may be wrapped in a single transaction.

        PostgreSQL forbids `CREATE/DROP INDEX CONCURRENTLY` (and a few others,
        e.g. VACUUM) inside a transaction block — yet the framework GENERATES
        concurrent-index DDL and its safety analysis RECOMMENDS it, so applying
        such a migration transactionally would fail. Returns False when the
        migration must run WITHOUT a wrapping transaction: any `CONCURRENTLY`
        statement, or an explicit `-- hyper:atomic = false` header marker (for
        other non-transactional ops). Non-atomic migrations are NOT rolled back
        on failure — a partial apply must be recovered manually.
        """
        if up_stmts is None:
            up_stmts, _ = self.parse_migration(filepath)
        for s in up_stmts:
            if "CONCURRENTLY" in s.upper():
                return False
        # Explicit opt-out marker in the file header (before -- UP).
        try:
            for line in filepath.read_text().split("\n"):
                st = line.strip().lower()
                if st == "-- up":
                    break
                compact = st.replace(" ", "")
                if compact.startswith("--hyper:atomic=false") or compact.startswith(
                    "--atomic:false"
                ):
                    return False
        except OSError:
            pass
        return True

    def parse_migration(self, filepath: Path) -> tuple[list[str], list[str]]:
        """Parse UP and DOWN SQL from a migration file.

        Returns (up_statements, down_statements).
        """
        content = filepath.read_text()
        up_stmts = []
        down_stmts = []

        section = None
        current: list[str] = []

        for line in content.split("\n"):
            stripped = line.strip()
            # Are we currently inside an unclosed dollar-quoted body OR an open
            # single-quoted string literal spanning multiple lines? If so, `;`,
            # `-- UP/DOWN` markers, and comment lines are all string/body text.
            prior = "\n".join(current)
            inside_dollar = _open_dollar_tag(prior) is not None
            inside_squote = _open_single_quote(prior)

            if not inside_dollar and not inside_squote:
                if stripped == "-- UP":
                    section = "up"
                    continue
                elif stripped == "-- DOWN":
                    # Flush any pending UP statement
                    if current:
                        stmt = "\n".join(current).strip()
                        if stmt and not stmt.startswith("--"):
                            up_stmts.append(stmt)
                    current = []
                    section = "down"
                    continue

            if section is None:
                continue

            # Outside a statement body, skip blank lines and standalone
            # comments. Once we're mid-statement (or inside a dollar body) we
            # keep every line verbatim so the SQL round-trips exactly.
            if not current and (not stripped or stripped.startswith("--")):
                continue

            current.append(line)

            # A statement terminates on a trailing `;` only when we're NOT inside
            # a dollar-quoted body NOR an open single-quoted string literal. Strip
            # any trailing inline `-- comment` first (seeding the stripper with
            # whether this line began inside a string) so `INSERT ...; -- note`
            # still terminates on its `;`, while a `;` inside a multi-line
            # `'foo;\nbar'` literal does not.
            joined = "\n".join(current)
            code = _line_code_before_comment(stripped, inside_squote).rstrip()
            if (
                code.endswith(";")
                and _open_dollar_tag(joined) is None
                and not _open_single_quote(joined)
            ):
                stmt = joined.strip()
                if stmt and not stmt.startswith("--"):
                    target = up_stmts if section == "up" else down_stmts
                    target.append(stmt)
                current = []

        # Flush remaining
        if current:
            stmt = "\n".join(current).strip()
            if stmt and not stmt.startswith("--"):
                target = up_stmts if section == "up" else down_stmts
                target.append(stmt)

        return up_stmts, down_stmts

    def write_snapshot(self, snapshot: SchemaSnapshot, migration_id: str) -> Path:
        """Save a schema snapshot to disk."""
        self.ensure_dir()
        snapshot.migration_id = migration_id
        filepath = self.dir / "snapshots" / f"{migration_id}_snapshot.json"
        filepath.write_text(_stdlib_json.dumps(snapshot.to_dict(), indent=2))
        return filepath

    def load_snapshot(self, migration_id: str) -> SchemaSnapshot | None:
        """Load a schema snapshot from disk."""
        filepath = self.dir / "snapshots" / f"{migration_id}_snapshot.json"
        if not filepath.exists():
            return None
        data = fast_json_loads(filepath.read_text())
        return SchemaSnapshot.from_dict(data)

    def latest_snapshot(self) -> SchemaSnapshot | None:
        """Load the most recent snapshot."""
        snap_dir = self.dir / "snapshots"
        if not snap_dir.exists():
            return None
        files = sorted(snap_dir.glob("*_snapshot.json"))
        if not files:
            return None
        data = fast_json_loads(files[-1].read_text())
        return SchemaSnapshot.from_dict(data)


# ─── Migration Engine ─────────────────────────────────────────────────────────


class MigrationEngine:
    """Core migration engine — orchestrates introspection, diffing, and execution."""

    def __init__(self, migrations_dir: str = "migrations"):
        self.files = MigrationFileManager(migrations_dir)
        self.state = MigrationStateManager

    async def makemigrations(
        self, db, name: str = "auto", dry_run: bool = False
    ) -> dict[str, list[Operation] | str | None]:
        """Generate migration from model changes vs live DB.

        Returns dict with 'operations', 'filepath', 'sql' keys.
        """
        # 1. Introspect live database
        db_snapshot = await DatabaseIntrospector.introspect(db)

        # 2. Extract model schemas from registry
        model_schemas = ModelExtractor.extract_all()

        if not model_schemas:
            return {
                "operations": [],
                "filepath": None,
                "sql": [],
                "message": "No models registered",
            }

        # 3. Diff models vs live DB; what only an operator can decide is
        # refused by name before anything is written.
        refusals: list[RepairRefusal] = []
        ops = SchemaDiffer.diff(model_schemas, db_snapshot, refusals)
        if refusals:
            raise MigrationRefused(tuple(refusals))

        if not ops:
            return {
                "operations": [],
                "filepath": None,
                "sql": [],
                "message": "No changes detected",
            }

        # 4. Safety analysis
        safety = await SafetyAnalyzer.analyze(ops, db)

        # 5. Generate SQL preview
        sql_preview = [op.up_sql() for op in ops]

        if dry_run:
            return {
                "operations": ops,
                "filepath": None,
                "sql": sql_preview,
                "safety": safety,
                "message": f"Dry run: {len(ops)} operations",
            }

        # 6. Write migration file
        number = self.files.next_number()
        filepath = self.files.write_migration(number, name, ops)

        return {
            "operations": ops,
            "filepath": filepath,
            "sql": sql_preview,
            "safety": safety,
            "message": f"Created migration {filepath.name} ({len(ops)} operations)",
        }

    # Stable 64-bit-ish advisory lock id derived from a constant label.
    _LOCK_LABEL = "hyper_migrations"

    @contextlib.asynccontextmanager
    async def _migration_lock(self, db):
        """Hold the migration advisory lock on ONE pinned backend session.

        A PostgreSQL *session-level* advisory lock is released only by the
        exact backend session that acquired it. The connection pool hands out
        an arbitrary session per call, so acquiring via ``db.query_val`` and
        releasing via ``db.execute`` can hit different sessions — the unlock
        silently no-ops and the lock leaks until that connection is recycled,
        wedging every future migration.

        We therefore pin a single connection for the whole lock → work →
        unlock lifecycle. The pinned connection just holds the lock; the
        actual DDL still runs on the pool (advisory locks are independent of
        which session performs the work).
        """
        # Scoped to the session's schema (hyperdjango.locks): the migrations
        # it serialises are this schema's; another schema's migrate does not
        # wait for them.
        lock_id = advisory_key_sql(f"'{self._LOCK_LABEL}'")
        lock_sql = f"SELECT pg_try_advisory_lock({lock_id})"
        unlock_sql = f"SELECT pg_advisory_unlock({lock_id})"

        # The pinned handle routes every query to this exact connection
        # instead of checking out a fresh pooled session, and is the value the
        # release takes.
        # Both native calls are classified: a server refusing the session
        # surfaces as OperationalError, not the raw native error.
        pinned = _classify_call(lambda: _db_conn_acquire(db._pool_handle))()
        try:
            rows = _classify_call(lambda: _db_query(pinned, lock_sql, []))()
            if not (rows and rows[0][0]):
                raise RuntimeError(
                    "Another migration is in progress. Wait for it to "
                    f"complete or run, in this schema: {unlock_sql}"
                )
            try:
                yield
            finally:
                # Unlock on the SAME pinned session that took the lock.
                with contextlib.suppress(Exception):
                    _db_query(pinned, unlock_sql, [])
        finally:
            _db_conn_release(pinned)

    async def migrate(
        self, db, target: str | None = None, fake: bool = False, dry_run: bool = False
    ) -> list[str]:
        """Apply pending migrations.

        Uses a PostgreSQL advisory lock (held on one pinned connection) to
        prevent concurrent migration runs. Returns applied migration names.
        """
        # A read-only dry run doesn't mutate anything — no lock required.
        if dry_run:
            return await self._migrate_inner(db, target, fake, dry_run)

        async with self._migration_lock(db):
            return await self._migrate_inner(db, target, fake, dry_run)

    async def _migrate_inner(self, db, target, fake, dry_run) -> list[str]:
        """Inner migration logic (called under advisory lock)."""
        await self.state.ensure_table(db)
        applied = await self.state.get_applied(db)

        # Get pending migrations
        all_migrations = self.files.list_migrations()
        pending = [m for m in all_migrations if m.stem not in applied]

        if target:
            # Apply up to target
            pending = [m for m in pending if m.stem <= target]

        if not pending:
            return []

        applied_names = []

        for migration_file in pending:
            up_stmts, _ = self.files.parse_migration(migration_file)

            if dry_run:
                logger.info("Would apply: {migration}", migration=migration_file.stem)
                for stmt in up_stmts:
                    logger.info("  {stmt}", stmt=stmt)
                applied_names.append(migration_file.stem)
                continue

            if fake:
                await self.state.record_applied(db, migration_file.stem)
                applied_names.append(migration_file.stem)
                continue

            atomic = self.files.migration_is_atomic(migration_file, up_stmts)

            if atomic:
                # Apply DDL + bookkeeping in ONE transaction so a failure leaves
                # neither a half-applied schema nor a stale hyper_migrations row.
                try:
                    async with db.transaction():
                        for stmt in up_stmts:
                            await db.execute(stmt)
                        # Record inside transaction — if this fails, DDL is rolled back
                        await self.state.record_applied(db, migration_file.stem)
                    applied_names.append(migration_file.stem)
                except Exception as e:
                    raise RuntimeError(
                        f"Migration {migration_file.stem} failed: {e}\n"
                        f"Database has been rolled back to pre-migration state."
                    ) from e
            else:
                # Non-transactional migration (CONCURRENTLY / explicit atomic=false).
                # PostgreSQL forbids these inside a transaction block, so each
                # statement auto-commits. There is NO rollback: a failure part-way
                # leaves earlier statements applied and the migration UNrecorded, so
                # a re-run re-executes from the start — recover manually (e.g. drop a
                # half-built INVALID index) before retrying.
                try:
                    for stmt in up_stmts:
                        await db.execute(stmt)
                    await self.state.record_applied(db, migration_file.stem)
                    applied_names.append(migration_file.stem)
                except Exception as e:
                    raise RuntimeError(
                        f"Non-atomic migration {migration_file.stem} failed: {e}\n"
                        f"It ran WITHOUT a transaction — the schema may be partially "
                        f"applied and was NOT recorded. Inspect the database and clean "
                        f"up (e.g. DROP any INVALID index) before re-running."
                    ) from e

        return applied_names

    async def rollback(self, db, target: str | None = None) -> list[str]:
        """Rollback migrations (most recent first).

        If target is given, rollback to (but not including) that migration.
        Returns list of rolled-back migration names.

        Runs under the same advisory lock as migrate() so a rollback can't
        race a concurrent migration.
        """
        async with self._migration_lock(db):
            return await self._rollback_inner(db, target)

    async def _rollback_inner(self, db, target: str | None) -> list[str]:
        """Inner rollback logic (called under the advisory lock)."""
        await self.state.ensure_table(db)
        applied_ordered = await self.state.get_applied_ordered(db)

        if not applied_ordered:
            return []

        # Determine which to rollback
        to_rollback = []
        for mig in reversed(applied_ordered):
            if target and mig["name"] <= target:
                break
            to_rollback.append(mig["name"])

        if not target and to_rollback:
            # Default: rollback only the last migration
            to_rollback = [to_rollback[0]]

        rolled_back = []
        for mig_name in to_rollback:
            # Find the migration file
            matching = [f for f in self.files.list_migrations() if f.stem == mig_name]
            if not matching:
                raise RuntimeError(
                    f"Cannot rollback {mig_name}: migration file not found"
                )

            _, down_stmts = self.files.parse_migration(matching[0])
            if not down_stmts:
                raise RuntimeError(f"Cannot rollback {mig_name}: no DOWN statements")

            try:
                async with db.transaction():
                    for stmt in down_stmts:
                        await db.execute(stmt)
                    # Record un-applied INSIDE the transaction so the DOWN DDL
                    # and the bookkeeping commit atomically. If recording were
                    # outside and the process died first, the row would still
                    # show as applied despite its schema having been reverted.
                    await self.state.record_unapplied(db, mig_name)
                rolled_back.append(mig_name)
            except Exception as e:
                raise RuntimeError(f"Rollback of {mig_name} failed: {e}") from e

        return rolled_back

    async def verify(self, db) -> dict[str, bool | list[str] | SchemaSnapshot]:
        """Verify models match live database schema.

        Returns dict with 'matches', 'drift' (list of issues), 'snapshot'.
        """
        db_snapshot = await DatabaseIntrospector.introspect(db)
        model_schemas = ModelExtractor.extract_all()
        ops = SchemaDiffer.diff(model_schemas, db_snapshot)

        drift = [op.description() for op in ops]

        return {
            "matches": len(drift) == 0,
            "drift": drift,
            "snapshot": db_snapshot,
        }

    async def snapshot(self, db) -> Path:
        """Save current schema snapshot to disk."""
        db_snapshot = await DatabaseIntrospector.introspect(db)

        applied = await self.state.get_applied_ordered(db)
        migration_id = applied[-1]["name"] if applied else "initial"

        filepath = self.files.write_snapshot(db_snapshot, migration_id)
        return filepath

    async def showmigrations(self, db) -> list[dict]:
        """List all migrations with applied status."""
        await self.state.ensure_table(db)
        applied = await self.state.get_applied(db)
        all_migrations = self.files.list_migrations()

        result = []
        for m in all_migrations:
            result.append(
                {
                    "name": m.stem,
                    "applied": m.stem in applied,
                    "file": str(m),
                }
            )
        return result

    async def squash(
        self, db, up_to: str | None = None
    ) -> dict[str, int | str | list[str]]:
        """Squash old migrations into a single initial migration + snapshot.

        1. Saves current schema as a snapshot
        2. Generates a single CREATE TABLE migration from the snapshot
        3. Removes old migration files
        4. Updates hyper_migrations to reflect the squash

        Args:
            up_to: squash all migrations up to (and including) this name.
                   If None, squashes ALL applied migrations.

        Returns dict with 'squashed_count', 'new_migration', 'snapshot_path'.
        """
        await self.state.ensure_table(db)
        applied = await self.state.get_applied_ordered(db)

        if not applied:
            return {"squashed_count": 0, "message": "No migrations to squash"}

        # Determine which to squash
        if up_to:
            to_squash = [m for m in applied if m["name"] <= up_to]
        else:
            to_squash = list(applied)

        if len(to_squash) < 2:
            return {
                "squashed_count": 0,
                "message": "Need at least 2 migrations to squash",
            }

        # 1. Save current schema snapshot
        db_snapshot = await DatabaseIntrospector.introspect(db)
        last_squashed = to_squash[-1]["name"]
        snapshot_path = self.files.write_snapshot(db_snapshot, last_squashed)

        # 2. Generate the initial migration the SAME way a fresh schema is
        # built: diff the (snapshot-present) models against an EMPTY schema so
        # the squash gets FK topo-ordering + deferred FKs (_order_creates),
        # M2M junction tables, and every secondary/vector/composite index —
        # not just bare CREATE TABLEs. Replaying squashed_initial then produces
        # a byte-for-byte equivalent schema.
        model_schemas = ModelExtractor.extract_all()
        present = [s for s in model_schemas if s.table in db_snapshot.tables]
        ops = SchemaDiffer.diff(present, SchemaSnapshot(tables={}))

        squash_number = 1
        squash_name = "squashed_initial"
        squash_file = self.files.write_migration(squash_number, squash_name, ops)

        # 3. Remove old migration files
        removed = 0
        for mig in to_squash:
            matching = [
                f for f in self.files.list_migrations() if f.stem == mig["name"]
            ]
            for f in matching:
                if f != squash_file:
                    f.unlink()
                    removed += 1

        # 4. Update migration state — replace all squashed entries with the new one
        for mig in to_squash:
            await self.state.record_unapplied(db, mig["name"])
        await self.state.record_applied(
            db, squash_file.stem, db_snapshot.compute_checksum()
        )

        return {
            "squashed_count": len(to_squash),
            "removed_files": removed,
            "new_migration": squash_file.name,
            "snapshot_path": str(snapshot_path),
            "message": (
                f"Squashed {len(to_squash)} migrations into {squash_file.name}. "
                f"Snapshot saved."
            ),
        }

    def generate_sql(self, target: str | None = None) -> str:
        """Generate SQL for pending migrations without connecting to database.

        Like Alembic's --sql offline mode. Returns the full SQL script
        that would be executed by `migrate`.
        """
        all_migrations = self.files.list_migrations()
        if target:
            # Match by number prefix or full stem
            try:
                target_num = int(target.split("_")[0])
                all_migrations = [
                    m for m in all_migrations if int(m.stem.split("_")[0]) <= target_num
                ]
            except ValueError, IndexError:
                all_migrations = [m for m in all_migrations if m.stem <= target]

        lines = [
            "-- Generated SQL for pending migrations",
            f"-- Migrations: {len(all_migrations)}",
            "",
        ]

        for migration_file in all_migrations:
            up_stmts, _ = self.files.parse_migration(migration_file)
            lines.append(f"-- Migration: {migration_file.stem}")
            lines.append(f"-- {'=' * 60}")
            for stmt in up_stmts:
                lines.append(stmt)
                if not stmt.strip().endswith(";"):
                    lines.append(";")
                lines.append("")
            # Record in migration table
            safe_name = migration_file.stem.replace("'", "''")
            lines.append(f"INSERT INTO hyper_migrations (name) VALUES ('{safe_name}');")
            lines.append("")

        return "\n".join(lines)

    async def check_schema_version(self, db, min_version: int) -> bool:
        """Check that database schema meets minimum version requirement.

        Raises RuntimeError if schema is too old.
        """
        await self.state.ensure_table(db)
        applied = await self.state.get_applied_ordered(db)

        if not applied:
            if min_version > 0:
                raise RuntimeError(
                    f"No migrations applied. Minimum required: {min_version}. "
                    f"Run: hyper migrate"
                )
            return True

        last_name = applied[-1]["name"]
        try:
            current_version = int(last_name.split("_")[0])
        except ValueError, IndexError:
            current_version = len(applied)

        if current_version < min_version:
            raise RuntimeError(
                f"Schema version {current_version} is below minimum {min_version}. "
                f"Run: hyper migrate"
            )
        return True


# ─── Helpers ───────────────────────────────────────────────────────────────────


def _sql_literal(value) -> str:
    """Convert a Python value to a SQL literal."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        # Escape single quotes
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    if value is None:
        return "NULL"
    # Fallback: escape quotes in string representation
    escaped = str(value).replace("'", "''")
    return f"'{escaped}'"


# ---------------------------------------------------------------------------
# Async Migration Runner — progress reporting + timing + safety
# ---------------------------------------------------------------------------


@dataclass
class MigrationResult:
    """Result of a single migration run."""

    name: str
    status: str  # "applied", "skipped", "failed", "dry_run", "fake"
    duration_ms: float = 0.0
    sql_statements: int = 0
    error: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class MigrationRunReport:
    """Complete report from a migration run."""

    results: list[MigrationResult] = field(default_factory=list)
    total_duration_ms: float = 0.0
    applied_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0

    @property
    def success(self) -> bool:
        return self.failed_count == 0


class AsyncMigrationRunner:
    """Enhanced migration runner with progress reporting and safety checks.

    Wraps MigrationEngine with:
    - Per-migration timing and progress callbacks
    - Dry-run with SQL preview and destructive operation warnings
    - Rollback safety checks (warn before data-destroying operations)
    - Migration profiling (duration per statement)

    Usage:
        runner = AsyncMigrationRunner(migration_system)
        report = await runner.run(db, on_progress=my_callback)
        print(f"Applied {report.applied_count} migrations in {report.total_duration_ms}ms")
    """

    # SQL patterns that indicate potentially destructive operations
    _DESTRUCTIVE_PATTERNS = (
        "DROP TABLE",
        "DROP COLUMN",
        "TRUNCATE",
        "DELETE FROM",
        "ALTER TABLE",  # Can drop NOT NULL, change types, etc.
    )

    def __init__(self, migration_system: MigrationEngine):
        self._system = migration_system

    def _check_destructive(self, statements: list[str]) -> list[str]:
        """Check for potentially destructive SQL statements."""
        warnings: list[str] = []
        for stmt in statements:
            upper = stmt.upper().strip()
            for pattern in self._DESTRUCTIVE_PATTERNS:
                if pattern in upper:
                    warnings.append(f"Potentially destructive: {stmt[:80]}")
                    break
        return warnings

    async def run(
        self,
        db,
        target: str | None = None,
        fake: bool = False,
        dry_run: bool = False,
        on_progress: Callable | None = None,
    ) -> MigrationRunReport:
        """Run migrations with progress reporting.

        Args:
            db: Database connection.
            target: Apply up to this migration name.
            fake: Record migrations as applied without running SQL.
            dry_run: Preview SQL without applying.
            on_progress: Callback(migration_name, status, index, total).

        Returns:
            MigrationRunReport with per-migration results and timing.
        """
        report = MigrationRunReport()
        run_start = time.monotonic()

        # Hold the migration advisory lock on ONE pinned connection for the
        # whole run (skipped for a read-only dry run). Reuses the engine's
        # pinned-connection helper: the old code acquired the lock via
        # ``query_val`` on one pooled session and released it via ``execute`` on
        # another, so the session-level unlock hit the wrong backend and the
        # lock leaked until that connection was recycled.
        lock_ctx = None
        if not dry_run:
            lock_ctx = self._system._migration_lock(db)
            try:
                await lock_ctx.__aenter__()
            except RuntimeError as e:
                # Lock unavailable → another migration is already in progress.
                report.results.append(
                    MigrationResult(name="<lock>", status="failed", error=str(e))
                )
                report.failed_count = 1
                report.total_duration_ms = round(
                    (time.monotonic() - run_start) * 1000, 2
                )
                return report

        try:
            await self._system.state.ensure_table(db)
            applied = await self._system.state.get_applied(db)
            all_migrations = self._system.files.list_migrations()
            pending = [m for m in all_migrations if m.stem not in applied]

            if target:
                pending = [m for m in pending if m.stem <= target]

            total = len(pending)
            for idx, migration_file in enumerate(pending):
                mig_start = time.monotonic()
                up_stmts, _ = self._system.files.parse_migration(migration_file)
                mig_name = migration_file.stem

                # Progress callback
                if on_progress is not None:
                    on_progress(mig_name, "starting", idx, total)

                # Safety check
                warnings = self._check_destructive(up_stmts)

                if dry_run:
                    result = MigrationResult(
                        name=mig_name,
                        status="dry_run",
                        sql_statements=len(up_stmts),
                        warnings=warnings,
                    )
                    report.results.append(result)
                    report.applied_count += 1
                    if on_progress is not None:
                        on_progress(mig_name, "dry_run", idx + 1, total)
                    continue

                if fake:
                    await self._system.state.record_applied(db, mig_name)
                    result = MigrationResult(
                        name=mig_name,
                        status="fake",
                        sql_statements=len(up_stmts),
                    )
                    report.results.append(result)
                    report.applied_count += 1
                    if on_progress is not None:
                        on_progress(mig_name, "fake", idx + 1, total)
                    continue

                # Apply within transaction
                try:
                    async with db.transaction():
                        for stmt in up_stmts:
                            await db.execute(stmt)
                        await self._system.state.record_applied(db, mig_name)

                    duration = (time.monotonic() - mig_start) * 1000
                    result = MigrationResult(
                        name=mig_name,
                        status="applied",
                        duration_ms=round(duration, 2),
                        sql_statements=len(up_stmts),
                        warnings=warnings,
                    )
                    report.results.append(result)
                    report.applied_count += 1

                    if on_progress is not None:
                        on_progress(mig_name, "applied", idx + 1, total)

                # blind-except: per-migration failure is captured into MigrationResult(status="failed") and halts the run (break below); caller inspects report.failed_count, so it is not silently dropped.
                except Exception as e:
                    duration = (time.monotonic() - mig_start) * 1000
                    result = MigrationResult(
                        name=mig_name,
                        status="failed",
                        duration_ms=round(duration, 2),
                        sql_statements=len(up_stmts),
                        error=str(e),
                        warnings=warnings,
                    )
                    report.results.append(result)
                    report.failed_count += 1

                    if on_progress is not None:
                        on_progress(mig_name, "failed", idx + 1, total)
                    break  # Stop on first failure

        finally:
            # Release on the SAME pinned session that acquired the lock.
            if lock_ctx is not None:
                with contextlib.suppress(Exception):
                    await lock_ctx.__aexit__(None, None, None)

        report.total_duration_ms = round((time.monotonic() - run_start) * 1000, 2)
        return report

    async def preview(self, db, target: str | None = None) -> MigrationRunReport:
        """Preview pending migrations without applying (alias for dry_run)."""
        return await self.run(db, target=target, dry_run=True)
