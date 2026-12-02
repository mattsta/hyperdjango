"""
Fixture system — dumpdata/loaddata for HyperDjango models.

Serialize model instances to JSON fixtures and load them back.
Supports natural keys, FK dependency ordering, and upsert semantics.

No Django dependency.

Usage:
    from hyperdjango.fixtures import dumpdata, loaddata

    # Dump all users and articles to JSON
    json_str = await dumpdata([User, Article])

    # Stream to a file (or to any text stream: write_dump([User], sys.stdout))
    await dumpdata([User], output_path="users.json")

    # Load from JSON string
    result = await loaddata('[{"model": "users", "pk": 1, "fields": {"name": "Alice"}}]')

    # Load from file
    result = await loaddata("fixtures/users.json")

    # Natural keys
    json_str = await dumpdata_natural(User, ["email"])
"""

import base64
import enum
import io
import ipaddress
import json as _stdlib_json
import pathlib
import tempfile
import types as _types
import typing as _typing
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TextIO, TypeForm
from uuid import UUID

from hyperdjango import graphorder
from hyperdjango.database import get_db
from hyperdjango.expressions import Q
from hyperdjango.fields import CustomField, apply_from_db, apply_to_db
from hyperdjango.graphorder import GraphCycle
from hyperdjango.mixins import VersionedMixin
from hyperdjango.models import (
    Model,
    _resolve_value,
    _sti_table_owner,
    declared_annotations,
)
from hyperdjango.native import fast_json_loads
from hyperdjango.query import QuerySet, _get_model_by_table
from hyperdjango.query_cache import get_query_cache, invalidate_or_defer
from hyperdjango.sqlident import qi
from hyperdjango.tenancy import get_tenant
from hyperdjango.validation.core.coercion import (
    format_datetime,
    format_duration,
    format_time,
    parse_datetime,
    parse_duration,
)
from hyperdjango.validation.core.model import validate_write
from hyperdjango.write_authority import WriteAuthority

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FixtureRecord:
    """A single fixture entry representing one model instance."""

    model_name: str
    pk: int | str | None
    fields: dict[str, object]


@dataclass(slots=True)
class LoadResult:
    """Result of a loaddata operation."""

    created: int = 0
    updated: int = 0
    skipped: int = 0
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Serialization helpers
# ---------------------------------------------------------------------------


def _serialize_value(value: object) -> object:
    """Convert a Python value to a JSON-safe representation.

    Handles datetime, date, time, timedelta, UUID, Decimal, bytes, and None.
    Passes through str, int, float, bool, list, and dict unchanged.
    """
    if value is None:
        return None
    # An enum member is its value — what the column holds and what the model's
    # enum field reads back. str() of a plain Enum is "Colour.RED", which loads
    # as that string.
    if isinstance(value, enum.Enum):
        return _serialize_value(value.value)
    if isinstance(value, datetime):
        # A ZoneInfo zone rides after the offset as its RFC 9557 name.
        return format_datetime(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        # A zone the ISO text cannot carry is refused, never dropped.
        return format_time(value)
    if isinstance(value, timedelta):
        # Its ISO 8601 duration, exact to the microsecond — the form a model's
        # JSON writes it in. A float count of seconds holds about sixteen
        # significant digits, so a long interval lost its microseconds and
        # ``timedelta.max`` rounded up to a value no timedelta can hold: the
        # fixture dumpdata wrote could not be loaded.
        return format_duration(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, bytes):
        return base64.b64encode(value).decode("ascii")
    if isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, list):
        return [_serialize_value(item) for item in value]
    if isinstance(value, dict):
        return {k: _serialize_value(v) for k, v in value.items()}
    if isinstance(
        value,
        (
            ipaddress.IPv4Address,
            ipaddress.IPv6Address,
            ipaddress.IPv4Network,
            ipaddress.IPv6Network,
        ),
    ):
        return str(value)
    # No str() fallback: a type without a documented form here would be
    # dumped as text that loads back as a string, not as the value.
    raise TypeError(
        f"dumpdata has no fixture form for {type(value).__name__}: {value!r}"
    )


def _deserialize_value(value: object, field_type: str) -> object:
    """Convert a JSON value back to the appropriate Python type.

    Args:
        value: The JSON value to convert.
        field_type: Target type name — "datetime", "date", "time", "timedelta",
            "uuid", "decimal", "bytes", "int", "float", "bool", "str".
    """
    if value is None:
        return None

    if field_type == "datetime":
        return parse_datetime(value)
    if field_type == "date":
        return date.fromisoformat(value)
    if field_type == "time":
        return time.fromisoformat(value)
    if field_type == "timedelta":
        return parse_duration(value)
    if field_type == "uuid":
        return UUID(value)
    if field_type == "decimal":
        return Decimal(value)
    if field_type == "bytes":
        return base64.b64decode(value)
    if field_type == "int":
        return int(value)
    if field_type == "float":
        return float(value)
    if field_type == "bool":
        return bool(value)
    if field_type == "str":
        return str(value)
    return value


def _dumped_value(custom: CustomField | None, value: object) -> object:
    """What a column contributes to a fixture: the form the COLUMN holds.

    A fixture is a copy of rows, so what it carries has to be what the rows
    carry. For a column declared with ``create_field(...)`` the instance
    attribute and the column are deliberately different values —
    ``EncryptedField`` holds ciphertext in the column and the clear string on
    the instance, ``DurationField`` holds a PostgreSQL interval and a
    ``timedelta``, ``UUIDField`` holds text and a ``UUID`` — and this used to
    read the INSTANCE. So ``dumpdata`` wrote the plaintext of every encrypted
    column into a file that gets committed, mailed and uploaded.

    ``apply_to_db`` is the same translation ``save()`` and ``bulk_create``
    apply on their way to the wire (``Model._prepare_insert_values``), so a
    dumped row and an inserted row are the same row.
    """
    if custom is None:
        return value
    if _holds_json(custom):
        # A json/jsonb column's form in a fixture is the document itself: the
        # fixture is JSON, and the driver hands the column back decoded, so the
        # document (validated by the field) is what dump and load agree on.
        return custom.validate(value)
    return apply_to_db(custom, value)


def _holds_json(custom: CustomField) -> bool:
    """Whether a custom field's column is json or jsonb."""
    return custom.db_type().strip().lower() in ("json", "jsonb")


def _loaded_value(custom: CustomField, value: object) -> object:
    """A fixture value for a custom-field column, back in the form it stores.

    The fixture holds the column's form, and ``loaddata`` writes with a raw
    INSERT that translates nothing — so the value has to reach the statement in
    the column's form. JSON does not carry Python types, though: a ``NUMERIC``
    arrives as a string, an interval as a string, an encrypted column as its
    token. ``apply_from_db`` is exactly the reader for that — it is what
    hydration calls on a value coming OFF the wire — and ``apply_to_db`` puts
    the result back, so the round trip goes through the field's own pair rather
    than through a guess about which Python type the text meant.

    An ``EncryptedField`` is re-encrypted on the way in, which is the point: the
    loaded row decrypts to the value that was dumped, and at no moment between
    the two does the plaintext exist anywhere but inside these two calls.
    """
    if value is None:
        return None
    if _holds_json(custom):
        return apply_to_db(custom, value)
    return apply_to_db(custom, apply_from_db(custom, value))


# Exact Python type → _deserialize_value field_type string. Order-independent
# because annotations resolve to exact types (datetime and date are distinct
# keys, bool and int are distinct keys).
_PYTYPE_TO_FIELDTYPE: frozendict[type, str] = frozendict(
    {
        datetime: "datetime",
        date: "date",
        time: "time",
        timedelta: "timedelta",
        UUID: "uuid",
        Decimal: "decimal",
        bytes: "bytes",
        bool: "bool",
        int: "int",
        float: "float",
        str: "str",
    }
)


def _unwrap_optional(ann: TypeForm[object]) -> TypeForm[object]:
    """Strip ``| None`` / ``Optional[...]`` down to the inner type."""
    origin = _typing.get_origin(ann)
    if origin is _typing.Union or origin is _types.UnionType:
        args = [a for a in _typing.get_args(ann) if a is not type(None)]
        if len(args) == 1:
            return args[0]
    return ann


def _resolve_field_types(model_class: type) -> dict[str, str]:
    """Map each column name to a :func:`_deserialize_value` field_type string.

    Reverses ``_serialize_value`` at load time: JSON stores datetime/Decimal/
    UUID/bytes/timedelta as strings/floats, but the binary pg encoder needs the
    real Python objects. Types are derived from the model's resolved annotations;
    FK columns carry the target PK (int); anything unrecognized maps to "" so
    :func:`_deserialize_value` passes it through unchanged.
    """
    try:
        hints = _typing.get_type_hints(model_class)
    # An unresolvable forward ref falls back to passthrough types, not a failed load.
    # blind-except: best-effort annotation resolution; any resolution error → safe passthrough
    except Exception:
        # The model layer's own reader, so the fallback still finds the columns
        # an abstract parent contributes — reading the model's own class dict
        # found none of them and typed every inherited timestamp as passthrough.
        hints = declared_annotations(model_class)
    result: dict[str, str] = {}
    for col_name, fmeta in model_class._meta.fields.items():
        if fmeta.foreign_key:
            result[col_name] = "int"
            continue
        ann = _unwrap_optional(hints.get(col_name))
        result[col_name] = _PYTYPE_TO_FIELDTYPE.get(ann, "")
    return result


# ---------------------------------------------------------------------------
# FK dependency sorting
# ---------------------------------------------------------------------------


def _sort_by_dependencies(model_classes: list[type]) -> list[type]:
    """Sort model classes so that FK targets come before dependents.

    Uses a simple topological sort. Models with FK references to other models
    in the list are placed after their targets.

    One model per table comes back. When the table's owner is listed — the
    model its table is created from, the root of a single-table hierarchy or
    the concrete model behind a proxy — it is that model, however the list is
    ordered; otherwise it is the first listed. The rule used to be "the class
    without an ``sti_type``", and a single-table root has one from the moment
    its first child is declared, so the table went to whichever class the
    caller happened to list first.

    A table's dependencies are those of every listed class on it, plus, for a
    single-table owner, the foreign keys its children declare — the owner is
    the class a fixture's rows are loaded through, and a child's foreign key
    is a column of its table.
    """
    table_to_model: dict[str, type] = {}
    for cls in model_classes:
        table = cls._meta.table
        existing = table_to_model.get(table)
        if existing is None or (existing is not cls and _sti_table_owner(cls) is cls):
            table_to_model[table] = cls

    # Build adjacency: model -> set of models it depends on
    deps: dict[str, set[str]] = {}
    for cls in model_classes:
        table = cls._meta.table
        table_deps = deps.setdefault(table, set())
        column_metas = [*cls._meta.fields.values()]
        column_metas.extend(fmeta for _, fmeta in cls._meta.sti_child_fields.values())
        for fmeta in column_metas:
            if fmeta.foreign_key:
                # FK can be "table" or "table.column" — extract table name
                fk_table = (
                    fmeta.foreign_key.split(".")[0]
                    if "." in fmeta.foreign_key
                    else fmeta.foreign_key
                )
                # A self-reference (a parent_id) orders nothing: the table
                # is created and loaded before any row refers to another.
                if fk_table in table_to_model and fk_table != table:
                    table_deps.add(fk_table)

    # Referenced tables first, ties in the order the classes were listed
    # (graphorder.order). Tables on a cycle follow the rest in that order:
    # their mutual foreign keys are the schema's to resolve, not the order's.
    try:
        result = graphorder.order(deps)
    except GraphCycle as found:
        result = [*found.placed, *found.unplaced]

    return [table_to_model[t] for t in result if t in table_to_model]


# ---------------------------------------------------------------------------
# dumpdata
# ---------------------------------------------------------------------------


def _dump_rows(model_class: type) -> QuerySet:
    """The rows a dump of ``model_class`` reads.

    A dump is the operator's copy of a table. On a scoped table (a
    ``TenantMixin`` row) inside a tenant context it is that tenant's rows; with
    no context it is every tenant's, each carrying its ``tenant_id`` — read
    through the explicit cross-tenant verb, since a scoped read with no
    context under ``TENANT_STRICT`` matches nothing and the dump would come
    back empty.
    """
    rows = model_class.objects
    if model_class._meta.row_scope_column is not None and get_tenant() is None:
        return rows.unscoped()
    return rows


#: Rows one FETCH of a dump's server-side cursor brings back. A dump holds at
#: most this many instances at once, whatever the table's size.
DUMP_CHUNK_SIZE: int = 1000


async def _table_instances(
    chosen: type, listed: list[type], chunk_size: int
) -> AsyncIterator[Model]:
    """Every row a dump of ``chosen``'s table holds, each as the class it is,
    streamed ``chunk_size`` at a time from a server-side cursor.

    A single-table owner's table holds rows of every class in its hierarchy,
    and a row carries the columns of its own class: dumped through the owner
    alone, every child-only column was left behind. So the owner's own rows
    come through the owner — every row no descendant's discriminator claims,
    a NULL or unknown one included — and each descendant's through its own
    manager, which returns rows of exactly that class with all its columns.

    Single-table children listed without their owner are dumped each through
    its own manager: the rows of the classes asked for, not the one listed
    first. Any other table is dumped through ``chosen``.
    """
    meta = chosen._meta
    sti_types = meta.sti_types
    if sti_types:
        descendants = [t for t, cls in sti_types.items() if cls is not chosen]
        column = meta.sti_column
        owned = _dump_rows(chosen).filter(
            ~Q(**{f"{column}__in": descendants}) | Q(**{f"{column}__isnull": True})
        )
        async for instance in owned.aiterator(chunk_size):
            yield instance
        for cls in sti_types.values():
            if cls is not chosen:
                async for instance in _dump_rows(cls).aiterator(chunk_size):
                    yield instance
        return
    if meta.sti_type is not None:
        dumped: list[type] = []
        for cls in listed:
            if (
                cls._meta.table == meta.table
                and cls._meta.sti_type is not None
                and cls not in dumped
            ):
                dumped.append(cls)
                async for instance in _dump_rows(cls).aiterator(chunk_size):
                    yield instance
        return
    async for instance in _dump_rows(chosen).aiterator(chunk_size):
        yield instance


@dataclass(slots=True)
class _FixtureWriter:
    """Writes a fixture's JSON array one record at a time.

    The text is what ``json.dumps(records, indent=indent, ensure_ascii=False)``
    produces for the whole list — each record is dumped alone and indented one
    level, which is all the enclosing list adds — so a streamed dump loads
    exactly as a built one did, and no dump holds more than one record's text.
    """

    out: TextIO
    indent: int | None
    count: int = 0

    def open(self) -> None:
        self.out.write("[")

    def write(self, record: dict[str, object]) -> None:
        text = _stdlib_json.dumps(record, indent=self.indent, ensure_ascii=False)
        if self.indent is None:
            self.out.write(text if self.count == 0 else ", " + text)
        else:
            # A newline inside a JSON value is escaped, so every raw newline
            # here is one json.dumps put between tokens.
            pad = " " * self.indent
            body = pad + text.replace("\n", "\n" + pad)
            self.out.write(("\n" if self.count == 0 else ",\n") + body)
        self.count += 1

    def close(self) -> None:
        if self.count and self.indent is not None:
            self.out.write("\n")
        self.out.write("]")


def _column_fields(instance: Model, skip: set[str]) -> dict[str, object]:
    """Every column of ``instance`` but ``skip``, each in its fixture form."""
    meta = type(instance)._meta
    custom_cols = meta.custom_field_columns
    fields: dict[str, object] = {}
    for col_name in meta.column_names:
        if col_name in skip:
            continue
        raw_value = _resolve_value(object.__getattribute__(instance, col_name))
        fields[col_name] = _serialize_value(
            _dumped_value(custom_cols.get(col_name), raw_value)
        )
    return fields


def _pk_record(instance: Model) -> dict[str, object]:
    """One instance as a primary-key fixture record."""
    meta = type(instance)._meta
    pk_field = meta.pk_field
    # A composite key is a tuple and no custom field translates one; the
    # single-key case is a column like any other.
    pk_custom = (
        None if meta.is_composite_pk else meta.custom_field_columns.get(pk_field)
    )
    return {
        "model": meta.table,
        "pk": _serialize_value(_dumped_value(pk_custom, instance.pk)),
        "fields": _column_fields(instance, {pk_field}),
    }


async def _stream_to_path(
    output_path: str, write: Callable[[TextIO], Awaitable[int]]
) -> str:
    """Run ``write`` into a file beside ``output_path``, then move it into place.

    A streamed dump is written while it is read, so a failure part-way would
    leave a truncated fixture where a complete one was expected; the file
    appears at ``output_path`` only once the whole array is written.
    """
    if ".." in str(output_path):
        raise ValueError(f"Path traversal not allowed: {output_path}")
    resolved = pathlib.Path(output_path).resolve()
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=resolved.parent,
        prefix=f".{resolved.name}.",
        suffix=".partial",
        delete=False,
    ) as handle:
        partial = pathlib.Path(handle.name)
        try:
            await write(handle)
        except BaseException:
            handle.close()
            partial.unlink(missing_ok=True)
            raise
    partial.replace(resolved)
    return str(resolved)


async def write_dump(
    model_classes: list[type],
    out: TextIO,
    *,
    indent: int | None = 2,
    chunk_size: int = DUMP_CHUNK_SIZE,
) -> int:
    """Stream a fixture of ``model_classes`` into ``out``; returns the record count.

    Tables are dumped in foreign-key order, each read through a server-side
    cursor ``chunk_size`` rows at a time and written a record at a time, so
    neither a table's rows nor its JSON text is ever held whole.
    """
    writer = _FixtureWriter(out, indent)
    writer.open()
    for model_class in _sort_by_dependencies(model_classes):
        async for instance in _table_instances(model_class, model_classes, chunk_size):
            writer.write(_pk_record(instance))
    writer.close()
    return writer.count


async def dumpdata(
    model_classes: list[type],
    output_path: str | None = None,
    indent: int | None = 2,
) -> str:
    """Dump model instances as a JSON fixture.

    With ``output_path`` the fixture is streamed into that file (see
    :func:`write_dump`) and the resolved path is returned; the text is never
    held whole. Without it the fixture text itself is returned — the caller
    asked for a string, so it holds one.

    Args:
        model_classes: List of Model subclasses to dump.
        output_path: If provided, write the fixture to this file path.
        indent: JSON indentation level (default 2).

    Returns:
        The fixture's JSON text, or the path written when ``output_path`` is
        given.
    """
    if output_path is not None:
        return await _stream_to_path(
            output_path, lambda out: write_dump(model_classes, out, indent=indent)
        )
    buffer = io.StringIO()
    await write_dump(model_classes, buffer, indent=indent)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# dumpdata with natural keys
# ---------------------------------------------------------------------------


async def write_dump_natural(
    model_class: type,
    natural_key_fields: list[str],
    out: TextIO,
    *,
    indent: int | None = 2,
    chunk_size: int = DUMP_CHUNK_SIZE,
) -> int:
    """Stream a natural-key fixture of ``model_class`` into ``out``.

    Each record names its row by ``natural_key_fields`` instead of the primary
    key. Rows are read through a server-side cursor ``chunk_size`` at a time
    and written one record at a time. Returns the record count.
    """
    meta = model_class._meta
    custom_cols = meta.custom_field_columns
    skip = {meta.pk_field, *natural_key_fields}
    writer = _FixtureWriter(out, indent)
    writer.open()
    async for instance in _dump_rows(model_class).aiterator(chunk_size):
        # The natural key in the column's form, like every other value here,
        # so the lookup it drives compares against what the column holds
        # rather than against the instance attribute.
        natural_key = [
            _serialize_value(
                _dumped_value(
                    custom_cols.get(nk_field),
                    _resolve_value(object.__getattribute__(instance, nk_field)),
                )
            )
            for nk_field in natural_key_fields
        ]
        writer.write(
            {
                "model": meta.table,
                "natural_key": natural_key,
                "natural_key_fields": natural_key_fields,
                "fields": _column_fields(instance, skip),
            }
        )
    writer.close()
    return writer.count


async def dumpdata_natural(
    model_class: type,
    natural_key_fields: list[str],
    indent: int | None = 2,
    output_path: str | None = None,
) -> str:
    """Dump model instances using natural keys instead of PKs.

    Natural keys are field combinations that uniquely identify a record
    without using the database primary key (e.g., username, email).

    With ``output_path`` the fixture is streamed into that file and the
    resolved path is returned; without it the fixture text is returned.
    """
    if output_path is not None:
        return await _stream_to_path(
            output_path,
            lambda out: write_dump_natural(
                model_class, natural_key_fields, out, indent=indent
            ),
        )
    buffer = io.StringIO()
    await write_dump_natural(model_class, natural_key_fields, buffer, indent=indent)
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# loaddata
# ---------------------------------------------------------------------------


def _parse_fixture_source(
    source: str | list[dict[str, object]],
) -> list[dict[str, object]]:
    """Parse fixture source into a list of record dicts.

    Accepts:
    - A JSON string
    - A file path (ending in .json or existing file)
    - A list of dicts (passed through)

    Raises ValueError on invalid input.
    """
    if isinstance(source, list):
        return source

    if not isinstance(source, str):
        raise ValueError(f"Expected str or list, got {type(source).__name__}")

    # Try as file path first
    if pathlib.Path(source).is_file():
        if ".." in str(source):
            raise ValueError(f"Path traversal not allowed: {source}")
        resolved = pathlib.Path(source).resolve()
        with resolved.open(encoding="utf-8") as f:
            data = fast_json_loads(f.read())
        if not isinstance(data, list):
            raise ValueError(
                f"Fixture file must contain a JSON array, got {type(data).__name__}"
            )
        return data

    # Try as JSON string
    try:
        data = fast_json_loads(source)
    except ValueError as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc

    if not isinstance(data, list):
        raise ValueError(f"Fixture JSON must be an array, got {type(data).__name__}")
    return data


async def _upsert_record(
    record_dict: dict[str, object],
    db: object,
) -> tuple[str, str | None]:
    """Insert or update a single fixture record.

    Returns:
        ("created", None) or ("updated", None) on success.
        ("error", error_message) on failure.
    """
    model_name = record_dict.get("model")
    if model_name is None:
        return ("error", "Record missing 'model' key")

    model_class = _get_model_by_table(model_name)
    if model_class is None:
        return ("error", f"Unknown model table: {model_name}")

    fields = record_dict.get("fields", {})

    # A record names its table, and a single-table owner's table holds rows
    # of every class in the hierarchy. The row is loaded through the class its
    # discriminator names, whose columns it carries — through the owner, a
    # child-only column was refused as an unknown field of the owner.
    sti_types = model_class._meta.sti_types
    if sti_types:
        discriminator = fields.get(model_class._meta.sti_column)
        if isinstance(discriminator, str):
            model_class = sti_types.get(discriminator, model_class)

    meta = model_class._meta
    pk_field = meta.pk_field

    # Determine if this is a natural key record
    natural_key = record_dict.get("natural_key")
    natural_key_field_names = record_dict.get("natural_key_fields")

    pk_value = record_dict.get("pk")

    # Validate fields exist on the model
    valid_columns = set(meta.column_names)
    for field_name in fields:
        if field_name not in valid_columns:
            return ("error", f"Unknown field '{field_name}' on model '{model_name}'")

    # Reverse _serialize_value: turn JSON strings/floats back into the real
    # datetime/Decimal/UUID/bytes/timedelta objects the binary pg encoder needs.
    # Without this, a dumpdata → loaddata round-trip corrupts (or rejects) every
    # non-primitive column.
    #
    # A column declared with create_field(...) goes the other way: the fixture
    # already holds the COLUMN's form (dumpdata wrote it), and the statements
    # below are raw INSERT/UPDATE which translate nothing, so the value is put
    # back through the field's own pair rather than typed from the model's
    # annotation — which describes the instance attribute, not the column, and
    # for these columns those are different things.
    type_map = _resolve_field_types(model_class)
    custom_cols = meta.custom_field_columns
    fields = {
        k: (
            _loaded_value(custom_cols[k], v)
            if k in custom_cols
            else _deserialize_value(v, type_map.get(k, ""))
        )
        for k, v in fields.items()
    }
    if pk_value is not None:
        pk_custom = custom_cols.get(pk_field)
        pk_value = (
            _loaded_value(pk_custom, pk_value)
            if pk_custom is not None
            else _deserialize_value(pk_value, type_map.get(pk_field, ""))
        )

    # A fixture row is a write like any other, so each value it carries is held
    # to its field's declaration — the same validators save() runs — before the
    # raw statements below put it in the table. A value the model forbids
    # (`qty=-9` under `Field(ge=0)`) is refused by name as ValidationErrors,
    # which fails this record and, with it, the load. A custom field's column
    # arrives in its STORED form and was already put back through that field's
    # own pair by `_loaded_value`, so it is not handed to a validator that
    # expects the attribute's form.
    checked = validate_write(
        model_class, {k: v for k, v in fields.items() if k not in custom_cols}
    )
    fields = {
        k: _resolve_value(checked[k]) if k in checked else v for k, v in fields.items()
    }
    # A record that rewrites a row moves its updated_at like every other
    # write; a record that carries its own (a dump being restored) keeps it.
    fields.update(model_class._stamp_set_based_update(fields))

    # A scoped table's row (a TenantMixin row) is loaded through the same insert
    # rule every ORM writer follows: the record names its tenant — inside a
    # tenant context one naming none is stamped with it and one naming another
    # is refused — and with no context a record naming none is refused by
    # name. The statements below then match the tenant beside the key and
    # never write it, so no record can reach or move another tenant's row.
    scope = meta.row_scope_column
    scope_value = None
    if scope is not None:
        scope_value = model_class._insert_scope_value(
            fields.get(scope), True, "loaddata"
        )
        fields[scope] = scope_value

    # Natural key lookup
    if natural_key is not None and natural_key_field_names is not None:
        # A natural key is read the same way the row's other columns are, and
        # for the same reason: JSON carries no Python types, so a uuid, a
        # numeric, a timestamp, an interval and a bytes column all arrive as a
        # string or a number. Without this reversal the key reached the lookup
        # and the INSERT as the text JSON happened to spell it, and the row was
        # either not found — so the load inserted a duplicate of a row it was
        # meant to update — or refused outright by a column that does not take
        # text. It is the same pair of calls the non-key fields go through, so
        # a key column and an ordinary column of the same type cannot disagree.
        #
        # Two forms come out of it, because two different consumers follow. The
        # ORM filter below wants the value in its PYTHON form: the
        # filter()/exclude() entry translates a custom-field value into its
        # column's form itself, once, and handing it a value already in that
        # form would translate it twice. The raw INSERT and UPDATE statements
        # translate nothing and want the COLUMN's form.
        filter_kwargs: dict[str, object] = {}
        key_columns: dict[str, object] = {}
        for nk_field, nk_value in zip(natural_key_field_names, natural_key):
            nk_custom = custom_cols.get(nk_field)
            if nk_custom is None:
                loaded = _deserialize_value(nk_value, type_map.get(nk_field, ""))
                filter_kwargs[nk_field] = loaded
                key_columns[nk_field] = loaded
            else:
                stored = _loaded_value(nk_custom, nk_value)
                key_columns[nk_field] = stored
                filter_kwargs[nk_field] = apply_from_db(nk_custom, stored)

        lookup = model_class.objects
        if scope is not None:
            # A natural key names a row within its tenant: the match is looked
            # for there, and only there. A key that itself names the tenant
            # must name the record's.
            if scope in key_columns and key_columns[scope] != scope_value:
                return (
                    "error",
                    f"{model_class.__name__} record's natural key names "
                    f"{scope}={key_columns[scope]!r}, its row names {scope_value!r}",
                )
            lookup = lookup.unscoped()
            filter_kwargs[scope] = scope_value
            key_columns[scope] = scope_value
        existing = await lookup.filter(**filter_kwargs).first()
        if existing is not None:
            if issubclass(model_class, VersionedMixin):
                return ("error", _versioned_rewrite(model_class, natural_key))
            # Update existing record
            all_fields = dict(fields)
            all_fields.update(key_columns)
            columns_to_update = [
                c
                for c in all_fields
                if c != pk_field and c != scope and c in valid_columns
            ]
            if columns_to_update:
                # The key this row is matched by has to be in the form its
                # column holds, which for a key declared with create_field(...)
                # is not `pk_values`' Python form. On a scoped table the
                # tenant is matched beside it and never SET.
                pk_vals = existing._pk_bind_values(meta)
                set_clauses = ", ".join(
                    f'"{col}" = ${i + 1}' for i, col in enumerate(columns_to_update)
                )
                values = [all_fields[col] for col in columns_to_update]
                where = meta.row_where_clause(start_param=len(values) + 1)
                values.extend(pk_vals)
                if scope is not None:
                    values.append(scope_value)
                sql = f'UPDATE "{meta.table}" SET {set_clauses} WHERE {where}'
                await db.execute(sql, *values)
            return ("updated", None)
        else:
            # Insert new record with natural key fields
            all_fields = dict(fields)
            all_fields.update(key_columns)
            columns = [c for c in meta.writable_columns if c in all_fields]
            values = [all_fields[c] for c in columns]
            placeholders = ", ".join(f"${i + 1}" for i in range(len(columns)))
            col_names = ", ".join(f'"{c}"' for c in columns)
            sql = f'INSERT INTO "{meta.table}" ({col_names}) VALUES ({placeholders})'
            await db.execute(sql, *values)
            return ("created", None)

    # PK-based upsert — atomic INSERT ... ON CONFLICT to avoid TOCTOU race
    if pk_value is not None:
        all_fields = dict(fields)
        all_fields[pk_field] = pk_value
        columns = [c for c in meta.column_names if c in all_fields]
        values = [all_fields[c] for c in columns]
        placeholders = ", ".join(f"${i + 1}" for i in range(len(columns)))
        col_names = ", ".join(f'"{c}"' for c in columns)
        # Build SET clause for ON CONFLICT (exclude PK from update). On a
        # scoped table the tenant is never SET, and the conflicting row is
        # updated only when it is already the record's tenant's — the row's
        # key is not enough to rewrite it.
        update_cols = [c for c in columns if c != pk_field and c != scope]
        if update_cols:
            set_clauses = ", ".join(f'"{c}" = EXCLUDED."{c}"' for c in update_cols)
            sql = (
                f'INSERT INTO "{meta.table}" ({col_names}) VALUES ({placeholders}) '
                f'ON CONFLICT ("{pk_field}") DO UPDATE SET {set_clauses}'
            )
            if scope is not None:
                sql += (
                    f' WHERE "{meta.table}"."{scope}" = EXCLUDED."{scope}" RETURNING 1'
                )
        else:
            sql = (
                f'INSERT INTO "{meta.table}" ({col_names}) VALUES ({placeholders}) '
                f'ON CONFLICT ("{pk_field}") DO NOTHING'
            )
        # Check existence before upsert to distinguish created vs updated
        where = meta.pk_where_clause(start_param=1)
        select = "1" if scope is None else f'"{scope}"'
        existing = await db.query(
            f'SELECT {select} FROM "{meta.table}" WHERE {where} LIMIT 1',
            pk_value,
        )
        was_existing = len(existing) > 0
        if was_existing and scope is not None and existing[0][scope] != scope_value:
            return (
                "error",
                _other_scope_row(model_class, pk_value, scope, scope_value),
            )
        if was_existing and issubclass(model_class, VersionedMixin):
            return ("error", _versioned_rewrite(model_class, pk_value))
        if scope is not None and update_cols:
            # A row of another tenant that appeared since the check above
            # matches no DO UPDATE and returns nothing: refused, not claimed.
            if not await db.query(sql, *values):
                return (
                    "error",
                    _other_scope_row(model_class, pk_value, scope, scope_value),
                )
        else:
            await db.execute(sql, *values)
        return ("updated", None) if was_existing else ("created", None)
    else:
        # No PK — insert only (auto-generate PK)
        columns = [c for c in meta.writable_columns if c in fields]
        values = [fields[c] for c in columns]
        placeholders = ", ".join(f"${i + 1}" for i in range(len(columns)))
        col_names = ", ".join(f'"{c}"' for c in columns)
        sql = f'INSERT INTO "{meta.table}" ({col_names}) VALUES ({placeholders})'
        await db.execute(sql, *values)
        return ("created", None)


def _other_scope_row(model: type, key: object, scope: str, named: object) -> str:
    """Why a fixture record may not write over a row of another tenant."""
    return (
        f"{model.__name__} row {key!r} already exists outside {scope}={named!r}, "
        f"the record's; loaddata does not rewrite or move another {scope}'s row"
    )


def _versioned_rewrite(model: type, key: object) -> str:
    """Why a fixture record may not overwrite a row of a versioned table."""
    return (
        f"{model.__name__} is versioned: loaddata will not rewrite its "
        f"existing row {key!r} in place — a version is replaced by save() or "
        f"update(), which keep the version they replace. Load it into a table "
        f"that does not hold the row yet (a restore into an empty table)."
    )


def _authority_refusals(
    records: list[dict[str, object]], referenced: list[type]
) -> list[str]:
    """Why a fixture may not be loaded past its tables' write authorities.

    A table that declares ``Meta.write_authority`` has one writer; a fixture
    row written straight into it skips everything that writer does (the audit
    line, the role-tree rules, the seat count). A whole-table declarer refuses
    every record; a column-scoped one refuses a record that sets an owned
    column. One message per table, naming it and its authority.
    """
    refusals: list[str] = []
    for model in referenced:
        authority: WriteAuthority | None = model._meta.write_authority
        if authority is None:
            continue
        table = model._meta.table
        if authority.columns:
            owned = sorted(
                {
                    name
                    for rec in records
                    if rec.get("model") == table and isinstance(rec.get("fields"), dict)
                    for name in rec["fields"]
                    if name in authority.columns
                }
            )
            if not owned:
                continue
            refusals.append(
                f"{model.__name__} ({table}): the fixture sets {owned}, which "
                f"only {authority.label} writes (Meta.write_authority); pass "
                f"bypass_write_authority=True (hyper loaddata "
                f"--bypass-write-authority) only to restore a dump"
            )
            continue
        refusals.append(
            f"{model.__name__} ({table}) is written only by {authority.label} "
            f"(Meta.write_authority); pass bypass_write_authority=True (hyper "
            f"loaddata --bypass-write-authority) only to restore a dump"
        )
    return refusals


async def loaddata(
    source: str | list[dict[str, object]],
    db: object | None = None,
    *,
    bypass_write_authority: bool = False,
) -> LoadResult:
    """Load fixture data into the database.

    Accepts a JSON string, file path, or list of dicts. Each record must have:
    - "model": table name (str)
    - "pk": primary key value (optional)
    - "fields": dict of field name -> value

    Records are processed in order. FK dependencies are handled by retrying
    failed records after all others have been processed.

    Args:
        source: JSON string, file path, or list of fixture dicts.
        db: Database instance. If None, uses the global database.
        bypass_write_authority: load rows into tables that declare
            ``Meta.write_authority`` (an operator restoring a dump). Without
            it such a fixture is refused, nothing is written, and each refused
            table is named in ``errors``.

    Returns:
        LoadResult with counts of created, updated, skipped, and errors.
    """
    if db is None:
        db = get_db()

    result = LoadResult()

    try:
        records = _parse_fixture_source(source)
    except ValueError as exc:
        result.errors.append(str(exc))
        return result

    if not records:
        return result

    # Order records by a real FK topological sort of the referenced models so a
    # dependent row is loaded after the row it references (the old fk-COUNT sort
    # got this wrong whenever a 1-FK table pointed at a 2-FK table).
    referenced: list[type] = []
    seen_tables: set[str] = set()
    for rec in records:
        tbl = rec.get("model", "")
        if tbl not in seen_tables:
            seen_tables.add(tbl)
            m = _get_model_by_table(tbl)
            if m is not None:
                referenced.append(m)
    if not bypass_write_authority:
        refusals = _authority_refusals(records, referenced)
        if refusals:
            result.errors.extend(refusals)
            result.skipped = len(records)
            return result
    table_rank = {
        m._meta.table: i for i, m in enumerate(_sort_by_dependencies(referenced))
    }
    # Stable sort preserves in-table order; unknown tables sort last.
    records = sorted(
        records, key=lambda r: table_rank.get(r.get("model", ""), len(table_rank))
    )

    class _LoadRollback(Exception):
        """Internal sentinel: signals the atomic load to roll back on errors."""

    async def _apply_one(record_dict: dict[str, object]) -> tuple[str, str | None]:
        # Per-record SAVEPOINT: a failed record rolls back only its own
        # savepoint, leaving the outer transaction usable so the remaining
        # records (and retries) can still run.
        try:
            async with db.transaction():
                return await _upsert_record(record_dict, db)
        # A per-record failure (commonly an unsatisfied FK a later record provides)
        # is captured for retry; the savepoint already rolled the partial row back.
        # blind-except: per-record load failure is captured for the retry pass, not propagated
        except Exception as exc:
            return "error", str(exc)

    # Atomicity: the whole load runs in ONE transaction. If any record is still
    # failing after retries make no further progress, roll the entire load back
    # (all-or-nothing) rather than leave a half-applied fixture committed.
    try:
        async with db.transaction():
            # Retry loop: reprocess failed records until a full pass makes no
            # progress (handles intra-table ordering, e.g. self-referential FKs).
            pending = list(records)
            while pending:
                retry_queue: list[tuple[dict[str, object], str | None]] = []
                progressed = False
                for record_dict in pending:
                    status, error = await _apply_one(record_dict)
                    if status == "created":
                        result.created += 1
                        progressed = True
                    elif status == "updated":
                        result.updated += 1
                        progressed = True
                    else:
                        retry_queue.append((record_dict, error))
                if not progressed:
                    # Remaining records are genuine (non-ordering) errors.
                    for _rd, error in retry_queue:
                        result.errors.append(error or "Unknown error")
                        result.skipped += 1
                    break
                pending = [rd for rd, _ in retry_queue]

            if result.errors:
                raise _LoadRollback

            # A fixture carries its rows' primary keys, and an explicit key
            # does not advance the column's sequence — so the next save()
            # drew a key the load had already used and failed on the primary
            # key. Every loaded table's sequence is moved past its highest
            # key, inside the load's transaction; a sequence already further
            # on is left where it is.
            for model in referenced:
                meta = model._meta
                if not meta.auto_field:
                    continue
                table = qi(meta.table)
                column = qi(meta.auto_field)
                await db.execute(
                    "SELECT setval(seq, GREATEST(top, "
                    "COALESCE(pg_sequence_last_value(seq), 0))) "
                    f"FROM (SELECT pg_get_serial_sequence($1, $2)::regclass AS seq, "
                    f"(SELECT MAX({column}) FROM {table}) AS top) AS s "
                    "WHERE seq IS NOT NULL AND top IS NOT NULL",
                    table,
                    meta.auto_field,
                )
            # A versioned row loaded without its entity_id is a first version
            # (a hand-written fixture carries none): it names its own key, as
            # save() makes a first version do. A dump carries every row's
            # entity_id, so a restore changes nothing here.
            for model in referenced:
                if issubclass(model, VersionedMixin):
                    meta = model._meta
                    await db.execute(
                        f"UPDATE {qi(meta.table)} SET {qi('entity_id')} = "
                        f"{qi(meta.pk_field)} WHERE {qi('entity_id')} IS NULL"
                    )
            # The load writes with raw INSERT/UPDATE, which raise no save
            # signal, so nothing else moves the query cache's version of the
            # tables it wrote: a cached query over one of them would keep
            # answering with the rows from before the load for its whole TTL.
            # Inside this transaction the invalidation waits for the commit,
            # and a rolled-back load changes nothing, so it moves nothing.
            cache = get_query_cache()
            for model in referenced:
                await invalidate_or_defer(cache, model._meta.table, db=db)
    except _LoadRollback:
        # Outer transaction rolled back — nothing was committed. Reflect that the
        # created/updated rows did NOT persist; keep the errors/skipped detail.
        result.created = 0
        result.updated = 0

    return result
