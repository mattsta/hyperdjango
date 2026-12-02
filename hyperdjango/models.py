"""
Model layer — dhi BaseModel + database integration.

Models are dhi BaseModel subclasses with database metadata.
Validation is built into the model layer — no separate form/serializer needed.

No Django dependency.

Usage:
    from hyperdjango import Model, Field
    from hyperdjango.models import ManyToManyField
    from hyperdjango.validation.core import EmailStr

    class User(Model):
        class Meta:
            table = "users"

        id: int = Field(primary_key=True, auto=True)
        name: str = Field()
        email: EmailStr = Field(unique=True)
        age: int = Field(ge=0, le=150, default=0)

    class Tag(Model):
        class Meta:
            table = "tags"
        id: int = Field(primary_key=True, auto=True)
        name: str = Field()

    class Article(Model):
        class Meta:
            table = "articles"
        id: int = Field(primary_key=True, auto=True)
        title: str = Field()
        author_id: int = Field(foreign_key=User)       # FK to User model
        tags: ClassVar = ManyToManyField(Tag)           # M2M via junction table

An annotation is a column unless it says otherwise. ``ClassVar`` says
otherwise: a name annotated ``ClassVar`` — bare, as above, or subscripted, as
in ``kind: ClassVar[str] = "article"`` — is a typed CLASS attribute, gets no
column, no DDL, no key in ``to_dict()`` and no per-instance value, and is read
off the class exactly as it was written. That is the reason the M2M idiom
spells it that way; the relation itself is exempt whatever its annotation,
because a junction table is not a column.
"""

import contextlib
import decimal
import enum
import json as _json
import math
import re
import threading
import types
import typing
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.balances import BalanceCache, balance_triggers, register_balances
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.constraints import (
    Check,
    CompiledCheck,
    CompiledExclude,
    ConstraintDefinitionError,
    Exclude,
    TableConstraint,
    Unique,
    acyclic_parent_check,
    compile_check,
    compile_exclude,
    enum_check,
    field_bounds_check,
    foreign_key_clause,
    unique_clause,
)
from hyperdjango.counters import CounterCache, counter_triggers, register_counters
from hyperdjango.database import Database, defer_effect, get_db, transaction_db
from hyperdjango.db.pgzig_connection import DatabaseError, is_already_exists
from hyperdjango.extension_ddl import (
    EXTENSION_SCHEMA_SQL,
    create_extension_statement,
    install_extension_ddl,
)
from hyperdjango.fields import (
    CustomField,
    _effective_custom_field,
    apply_from_db,
    apply_to_db,
)
from hyperdjango.hash_partition import HashPartition, hash_partition_ddl
from hyperdjango.hierarchy import AcyclicGuard, AcyclicParent, is_acyclic_guard_name
from hyperdjango.immortal import (
    immortal,
    immortalize_values,
    object_setattr,
    pin_class,
    pin_closure,
    pin_descriptors,
)
from hyperdjango.immutable_columns import (
    ColumnFreeze,
    declared_column_freeze,
    immutable_columns_trigger,
    refuse_frozen_delete,
    refuse_frozen_save,
    resolve_column_freeze,
)
from hyperdjango.journal import (
    JournalBalance,
    journal_triggers,
    validate_journal_balance,
)
from hyperdjango.lockwait import (
    DdlLockTimeout,
    execute_bounded_ddl,
    execute_bounded_ddl_batch,
)
from hyperdjango.lookups import KeySplitter
from hyperdjango.model_annotations import (  # noqa: F401  — strip_annotated re-exported
    _annotation_is_nullable,
    declared_annotations,
    strip_annotated,
)
from hyperdjango.multi_db import get_connections
from hyperdjango.pgtypes import (
    COLUMN_TYPES_BY_NAME,
    INTEGER_COLUMN_RANGES,
    enum_column_type,
)
from hyperdjango.postgres import TRIGRAM_OPCLASS, SearchSpec
from hyperdjango.query import (  # noqa: F401  — Deferred*/insert_returning_columns re-exported
    DeferredColumn,
    DeferredFieldError,
    DeferredSpec,
    QuerySet,
    StaleObjectError,
    _get_model_by_table,
    _model_registry,
    _register_model,
    discard_deleted_row_files,
    discard_replaced_files,
    file_returning_clause,
    insert_returning_columns,
    model_key_splitter,
    new_condition_keys,
    pin_manager_queryset,
    refuse_naive_instant,
    replaced_file_columns,
    replaced_files_returning,
    transition,
)
from hyperdjango.query_cache import get_query_cache, invalidate_or_defer
from hyperdjango.request import UploadedFile
from hyperdjango.retention import delete_passage, register_retention
from hyperdjango.schema_objects import (
    BoundTrigger,
    SchemaObjects,
    SqlFunction,
    SqlTrigger,
    SqlView,
    validate_functions,
    validate_triggers,
    validate_views,
)
from hyperdjango.signals import (
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)
from hyperdjango.sqlident import qi, validate_identifier
from hyperdjango.table_comments import TableComments, validate_comment
from hyperdjango.table_storage import TableStorage
from hyperdjango.table_triggers import (
    TableTrigger,
    append_only_trigger,
    change_token_trigger,
    is_framework_trigger_name,
)
from hyperdjango.unlogged_sequences import logged_sequences_sql
from hyperdjango.uploads import (
    IMAGE_UPLOAD_POLICY,
    INLINE_SAFE_TYPES,
    OPAQUE_TYPE,
    UploadPolicy,
)
from hyperdjango.validation.core import BaseModel as _BaseModel
from hyperdjango.validation.core import Field as _DhiField
from hyperdjango.validation.core import FieldInfo
from hyperdjango.validation.core.coercion import Coerce
from hyperdjango.validation.core.fields import _MISSING
from hyperdjango.validation.core.model import (
    fold_constraints,
    fresh_default,
    is_classvar_annotation,
    owned_store,
    stored_container,
    stored_container_value,
    validate_write,
)
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.where import BindValue, WhereNode
from hyperdjango.write_authority import (
    WriteAuthority,
    authority_queryset_class,
    normalize_write_authority,
    refuse_owned_save,
    validate_owned_columns,
)

if typing.TYPE_CHECKING:
    from hyperdjango.storage import Storage


def _validated_columns(instance, columns: tuple[str, ...]) -> dict[str, object]:
    """The values ``instance`` writes to ``columns``, through the field validators.

    Every writer of a row from an instance — ``save()``'s INSERT and UPDATE,
    ``bulk_create``, ``bulk_update`` — reads the columns it writes here, so a
    value assigned after construction (``obj.qty = -5``) is held to the same
    ``Field(...)`` declaration the constructor enforced
    (:func:`hyperdjango.validation.core.model.validate_write`). A validator
    that changed the value — a stripped string, an enum member for its raw
    value — leaves the changed value on the instance as well, so the object
    and its row agree.
    """
    # dynamic-attr: reading this user model instance's columns, whose names come from meta at runtime
    raw = {col: getattr(instance, col) for col in columns}
    checked = validate_write(type(instance), raw)
    store = None
    for col, value in checked.items():
        if value is not raw[col]:
            if store is None:
                store = owned_store(type(instance))
            # dynamic-attr: writing back the validated value of a column named at runtime
            store(instance, col, value)
    return checked


#: Value types a caller can change IN PLACE (``obj.tags.append(x)``,
#: ``obj.settings["k"] = v``). A loaded instance shares these objects with the
#: row it was read from, so "the attribute still holds the object it was loaded
#: with" says nothing about whether its contents moved — such a column is
#: written whenever it still holds its loaded object.
_IN_PLACE_MUTABLE_TYPES: frozenset[type] = frozenset({dict, list, set, bytearray})

#: Stands for "the loaded row did not carry this column".
_NOT_LOADED = immortal(object())


def _unchanged_since_load(current, stored, custom: CustomField | None) -> bool:
    """Whether a column's value on the instance is still the one it was read as.

    ``stored`` is the column as the database handed it over (or as the last
    write bound it): a raw enum value, a custom field's stored form. ``current``
    is the attribute. The comparison is deliberately strict — a different type,
    a Decimal of a different scale, a zero of a different sign all count as a
    change and are written — because a false "changed" costs one column in a
    SET clause, while a false "unchanged" drops the caller's write.
    """
    if stored is _NOT_LOADED:
        return False
    if custom is not None:
        stored = apply_from_db(custom, stored)
    if current is stored:
        return type(current) not in _IN_PLACE_MUTABLE_TYPES
    if isinstance(current, enum.Enum) and custom is None:
        current = current.value
    if type(current) is not type(stored) or current != stored:
        return False
    if type(current) is decimal.Decimal:
        return current.as_tuple() == stored.as_tuple()
    if type(current) is float and current == 0.0:
        return _float_sign(current) == _float_sign(stored)
    return True


def _float_sign(value: float) -> float:
    return math.copysign(1.0, value)


def _named_update_columns(model: type, meta, names: Iterable[str]) -> frozenset[str]:
    """The columns ``save(update_fields=...)`` names, refused by name if unknown.

    Only a column this model writes can be named: a key column is what the
    UPDATE's WHERE matches on, and anything else is not a column at all. A bare
    string is refused rather than read as a set of one-letter names.
    """
    if isinstance(names, str):
        raise TypeError(
            f"{model.__name__}.save(update_fields=...) takes a list of column "
            f"names, not the string {names!r}"
        )
    named = frozenset(names)
    writable = frozenset(meta.writable_columns).difference(meta.pk_fields)
    unknown = sorted(named - writable)
    if unknown:
        raise ValueError(
            f"{model.__name__}.save(update_fields=...) names {unknown}, which "
            f"are not columns it writes; writable: {sorted(writable)}"
        )
    return named


def _resolve_value(val):
    """A field value in the form the database stores: an Enum as its ``.value``.

    A module function rather than a staticmethod on ``Model``: it runs per
    saved column and per ``to_dict`` field, and a staticmethod reached through
    ``self`` is a read the interpreter never specialises — on a free-threaded
    build that read takes the lock of the model class every thread shares.
    """
    if isinstance(val, enum.Enum):
        return val.value
    return val


def _format_vector(val):
    """Format a Python list/tuple of floats as a pgvector bracket
    literal: ``[v1,v2,...]``.

    pg.zig's generic list-to-array path produces PostgreSQL array
    literal format (``{v1,v2,...}``), which pgvector rejects.
    Model._insert/_update call this helper for every value whose
    column name is in ``meta.vector_columns``. Non-list values
    (already-formatted strings, None) pass through unchanged so
    callers who want to hand-format a vector can still do so.
    A module function for the reason :func:`_resolve_value` gives.
    """
    if val is None:
        return None
    if isinstance(val, (list, tuple)):
        return "[" + ",".join(f"{float(v):.8g}" for v in val) + "]"
    return val


def _resolve_instance_db(model_cls, *, for_write: bool):
    """Resolve the database connection for an instance-level operation.

    Mirrors ``QuerySet._get_db``: honors ``Meta.database`` per-model binding
    and the configured read/write router via the live connection manager, so
    instance ``save()``/``delete()``/``refresh_from_db()`` route to the SAME
    connection the QuerySet path would — never silently to the global default
    (which caused a read-here/write-there split-brain for models bound to a
    non-default database). Falls back to ``get_db()`` when no multi-database
    manager is configured.
    """
    try:
        conns = get_connections()
        if conns is not None and conns._databases:
            if for_write:
                return conns.resolve_for_write(model_cls)
            return conns.resolve_for_read(model_cls)
    except ImportError, KeyError:
        pass
    return get_db()


@dataclass(frozen=True, slots=True)
class DatabaseDefault:
    """Marker for a DATABASE-side column default expressed as raw SQL.

    Pass an instance as ``Field(db_default=...)`` when the default must be
    evaluated by PostgreSQL on INSERT rather than by Python. The wrapped
    string is emitted verbatim into the column's ``DEFAULT <expr>`` clause,
    so it can be any valid SQL expression — a function call, a constant, or
    a more complex expression.

    Examples:
        id: str = Field(primary_key=True,
                        db_default=DatabaseDefault("gen_random_uuid()"))
        created_at: datetime = Field(db_default=DatabaseDefault("now()"))
        region: str = Field(db_default=DatabaseDefault("current_setting('app.region')"))

    A plain Python literal (``db_default=0``, ``db_default="active"``) is
    SQL-quoted/escaped automatically and does NOT need this wrapper — use
    ``DatabaseDefault`` only when you want raw, un-quoted SQL.
    """

    sql: str


def _singularize(word: str) -> str:
    """Simple English singularization for table names.

    Handles common plural patterns:
    - addresses → address (drop -es after -ss, -sh, -ch, -x, -z)
    - categories → category (-ies → -y)
    - statuses → status (-ses → -s for -us words)
    - books → book (drop -s)
    """
    if len(word) <= 1:
        return word
    if word.endswith("ies") and len(word) > 3:
        return word[:-3] + "y"
    if word.endswith("ses") and word[:-2].endswith(("s", "u")):
        return word[:-2]
    if word.endswith("es") and word[:-2].endswith(("ss", "sh", "ch", "x", "z")):
        return word[:-2]
    if word.endswith("es") and len(word) > 3:
        return word[:-1]
    if word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


def _table_to_fk_col(table_name: str) -> str:
    """Derive a FK column name from a table name.

    "test_books" -> "book_id"
    "users" -> "user_id"
    "addresses" -> "address_id"
    "categories" -> "category_id"
    """
    parts = table_name.split("_")
    base = parts[-1] if len(parts) > 1 else parts[0]
    return f"{_singularize(base)}_id"


# Registry: maps id(FieldInfo) -> db metadata dict


def Field(
    default=_MISSING,
    *,
    primary_key=False,
    auto=False,
    unique=False,
    index=False,
    editable=True,
    foreign_key=None,
    related_name=None,
    on_delete=None,
    db_default=_MISSING,
    **kwargs,
):
    """Create a FieldInfo with optional database metadata.

    All metadata is stored directly on the FieldInfo dataclass — no external
    registries or wrappers.

    Special handling for default="now()":
        - DB side: generates DEFAULT now() in CREATE TABLE (auto-set on INSERT)
        - Python side: uses the native UTC clock as the default value (not the string)
        The value is set once when the row is created and never updated.

    Args:
        primary_key: This field is the primary key.
        auto: Auto-increment (SERIAL).
        unique: UNIQUE constraint.
        index: Create an index.
        editable: When False, the field is NEVER writable through a
            ModelSerializer — always read-only, even under ``fields="__all__"``.
            Privileged code may still assign it directly on the instance. Use it
            to protect security-sensitive columns (e.g. ``is_staff``,
            ``is_superuser``, ``password_hash``) from mass assignment via a
            request body.
        foreign_key: Table name this FK points to (e.g., "users").
        related_name: Name for the reverse relation on the target model.
            Defaults to "{model_name}s" (lowercase + "s").
        on_delete: FK action on parent delete: "CASCADE", "SET NULL", "RESTRICT".
        db_default: A DATABASE-level column default, evaluated by PostgreSQL on
            INSERT (distinct from the Python-side ``default``). Accepts either a
            Python literal (e.g. ``0``, ``"active"``, ``True``) which is
            SQL-quoted/escaped automatically, or a :class:`DatabaseDefault`
            wrapping a raw SQL expression (e.g.
            ``DatabaseDefault("gen_random_uuid()")``,
            ``DatabaseDefault("now()")``). A column with a ``db_default`` (PK
            or not) is omitted from INSERT when no explicit value is supplied,
            letting the DB fill it; the generated value is read back after save.
    """
    # Handle default="now()" — split into Python default + DB default
    resolved_db_default = _MISSING
    if default == "now()":
        resolved_db_default = DatabaseDefault("now()")  # for DDL generation
        default = _MISSING  # let default_factory handle Python side
        # The native UTC clock: same aware datetime, without libc's calendar
        # mutex. This factory runs once per constructed instance of any model
        # declaring a ``default="now()"`` column.
        kwargs["default_factory"] = utc_now

    # An explicit db_default= always wins over the inferred "now()" default.
    if db_default is not _MISSING:
        resolved_db_default = db_default

    field_info = _DhiField(
        default,
        primary_key=primary_key,
        auto=auto,
        unique=unique,
        index=index,
        editable=editable,
        foreign_key=foreign_key,
        related_name=related_name,
        on_delete=on_delete,
        **kwargs,
    )

    # Store db_default for DDL generation (read by generate_ddl_for_model and
    # cli.py). The FieldInfo slot is typed str | None, but at runtime it
    # carries either a DatabaseDefault marker or a Python literal
    # — _db_default_to_sql() below normalizes both into a DEFAULT clause.
    if resolved_db_default is not _MISSING:
        field_info.db_default = resolved_db_default

    return field_info


def VectorField(
    dimensions: int = 1536,
    *,
    index_type: str = "hnsw",
    index_ops: str = "vector_cosine_ops",
    index_params: dict[str, int] | None = None,
    index: bool = True,
    **kwargs,
):
    """Create a vector field for pgvector embeddings.

    Stores fixed-dimension float32 vectors in PostgreSQL using the pgvector
    extension. Supports HNSW and IVFFlat indexing for sub-millisecond
    approximate nearest neighbor search.

    Args:
        dimensions: Fixed vector dimension (e.g., 1536 for OpenAI ada-002,
            768 for sentence-transformers, 3072 for text-embedding-3-large).
        index_type: Index algorithm — "hnsw" (default, faster queries) or
            "ivfflat" (faster builds, lower memory).
        index_ops: PostgreSQL operator class for distance metric:
            - "vector_cosine_ops" (default) — cosine distance (<=>)
            - "vector_l2_ops" — Euclidean/L2 distance (<->)
            - "vector_ip_ops" — inner product (<#>)
        index_params: Index tuning parameters for WITH clause.
            HNSW: {"m": 16, "ef_construction": 64}
            IVFFlat: {"lists": 100}
        index: Create a vector index (default True).

    Usage:
        class Document(Model):
            class Meta:
                table = "documents"
            id: int = Field(primary_key=True, auto=True)
            title: str = Field()
            embedding: list[float] = VectorField(
                dimensions=1536,
                index_params={"m": 16, "ef_construction": 64},
            )

        # Query by similarity:
        docs = await Document.objects.filter(
            embedding__cosine_distance=(query_vec, 0.2)
        ).all()
    """
    return _DhiField(
        default=_MISSING,
        index=index,
        vector_dimensions=dimensions,
        vector_index_type=index_type,
        vector_index_ops=index_ops,
        vector_index_params=index_params,
        **kwargs,
    )


def _resolve_fk(fk: str | type | None) -> str | None:
    """Resolve a foreign_key value to a table name string.

    Accepts:
      - None → None
      - Model class (with _meta.table) → table name string
      - "table_name" or "table_name.column" → passed through
      - "ClassName" (PascalCase, no dots/underscores) → resolved via model registry
    """
    if fk is None:
        return None
    if isinstance(fk, type):
        meta = fk.__dict__.get("_meta")
        if meta is None:
            msg = f"foreign_key={fk.__name__} is not a Model class (no _meta)"
            raise TypeError(msg)
        return meta.table
    # String: check if it's a forward class name reference (PascalCase)
    if fk and fk[0].isupper() and "_" not in fk and "." not in fk:
        for table_name, model_cls in _model_registry.items():
            if model_cls.__name__ == fk:
                return table_name
    return fk


def _get_db_meta(field_info):
    """Get db metadata from the FieldInfo directly.

    Resolves class-based FK references (e.g., foreign_key=User) to table
    name strings at metaclass time. All downstream consumers receive plain
    string table names.
    """
    return {
        "primary_key": field_info.primary_key,
        "auto": field_info.auto,
        "unique": field_info.unique,
        "index": field_info.index,
        "editable": field_info.editable,
        "foreign_key": _resolve_fk(field_info.foreign_key),
        "related_name": field_info.related_name,
        "one_to_one": field_info.one_to_one,
        "on_delete": field_info.on_delete,
        "has_db_default": field_info.db_default is not None,
        # Field(description=...) is the column's COMMENT ON COLUMN too.
        "comment": None
        if not field_info.description
        else validate_comment(field_info.description, "Field(description=...)"),
        # Field(renamed_from=...) names a column of the live table, so it is
        # held to the identifier rule every column name is.
        "renamed_from": None
        if field_info.renamed_from is None
        else validate_identifier(
            field_info.renamed_from, kind="column", source="Field(renamed_from=...)"
        ),
    }


def OneToOneField(
    foreign_key: str | type,
    *,
    related_name: str | None = None,
    default=_MISSING,
    index: bool = True,
    **kwargs,
):
    """A ForeignKey with UNIQUE constraint — one-to-one relationship.

    The column stores an integer FK, and the UNIQUE constraint ensures at most
    one row can reference each target row.

    Usage:
        class UserProfile(Model):
            class Meta:
                table = "profiles"
            id: int = Field(primary_key=True, auto=True)
            user_id: int = OneToOneField("users", related_name="profile")
            bio: str = Field(default="")

        # Forward access (standard FK):
        profile = await UserProfile.objects.filter(user_id=user.id).first()

        # Reverse access via select_related or manual query:
        user_with_profile = await User.objects.select_related("profile").first()
    """
    return _DhiField(
        default,
        unique=True,
        index=index,
        foreign_key=foreign_key,
        related_name=related_name,
        one_to_one=True,
        **kwargs,
    )


# ── File / Image field registry ──────────────────────────────────────────


def FileField(
    upload_to: str = "uploads/",
    default: str = "",
    *,
    policy: UploadPolicy | None = None,
    **kwargs,
):
    """A string field that stores a file path relative to the storage root.

    All metadata stored directly on the FieldInfo via its upload_to,
    file_field_type and upload_policy attributes — no external registries or
    wrappers. With a ``policy``, :func:`save_uploaded_file` holds every
    upload saved to the column to it (``UploadPolicy.accept``: the
    extension in its table, the size in bounds, the bytes carrying the
    type's signature) before anything is stored.

    The model declares where its files are stored (``Meta.file_storage``); a
    model with a file column and no storage is refused at class creation.
    Deleting a row — ``instance.delete()`` or ``QuerySet.delete()`` — removes
    the files it named once the delete commits (kept if it rolls back, and
    kept while another row of the table still names the same file). Writing a
    new path into the column — ``save()``, ``QuerySet.update()``,
    ``bulk_update()`` — removes the replaced file under the same rule.

    Usage:
        media = FileSystemStorage(location="/srv/media")

        class Product(Model):
            class Meta:
                table = "products"
                file_storage = media
            id: int = Field(primary_key=True, auto=True)
            image: str = FileField(upload_to="products/")
            document: str = FileField(upload_to="docs/")

        # Save an uploaded file (to Meta.file_storage), then the row:
        from hyperdjango.models import save_uploaded_file
        await save_uploaded_file(product, "image", content, "photo.jpg")
        await product.save()
    """
    return _DhiField(
        default,
        upload_to=upload_to.rstrip("/") + "/",
        file_field_type="file",
        upload_policy=policy,
        **kwargs,
    )


def ImageField(
    upload_to: str = "images/",
    default: str = "",
    *,
    policy: UploadPolicy = IMAGE_UPLOAD_POLICY,
    **kwargs,
):
    """A FileField whose uploads are images a browser may display in place.

    Every upload saved to the column is held to ``policy`` — by default
    :data:`~hyperdjango.uploads.IMAGE_UPLOAD_POLICY` (PNG, JPEG, GIF, WebP,
    each checked by its signature, at most 10 MiB) — so a script named
    ``photo.png`` is refused rather than stored as an image. The policy may
    issue only inline-safe raster types (``INLINE_SAFE_TYPES``): SVG, HTML
    and PDF can carry script, and an image column is the one a page shows in
    place. A column for other files is a ``FileField(policy=...)``.

    Usage:
        class Product(Model):
            photo: str = ImageField(upload_to="products/photos/")
    """
    not_inline = sorted(policy.served_types - INLINE_SAFE_TYPES)
    if not_inline:
        raise ValueError(
            f"ImageField(policy=...) issues {not_inline}, which a browser may not "
            f"display in place; an ImageField takes only {sorted(INLINE_SAFE_TYPES)} "
            f"— use FileField(policy=...) for other files"
        )
    return _DhiField(
        default,
        upload_to=upload_to.rstrip("/") + "/",
        file_field_type="image",
        upload_policy=policy,
        **kwargs,
    )


def _get_file_meta(field_info):
    """Get file field metadata from the FieldInfo directly."""
    if field_info.file_field_type is None:
        return None
    return {
        "upload_to": field_info.upload_to,
        "field_type": field_info.file_field_type,
        "policy": field_info.upload_policy,
    }


def _is_file_field(field_info) -> bool:
    """Check if a field is a FileField or ImageField."""
    return field_info.file_field_type is not None


_UNSAFE_FILENAME_CHARS = immortal(re.compile(r"[^A-Za-z0-9._-]"))


def _sanitize_upload_filename(filename: str) -> str:
    """Reduce a user-supplied upload filename to a safe basename.

    Strips directory components (path traversal via ``/`` or ``\\``), null bytes
    and control characters, replaces any char outside ``[A-Za-z0-9._-]`` with
    ``_``, and removes leading dots (no ``..`` / hidden dotfiles). Falls back to
    ``"upload"`` when nothing safe remains.
    """
    name = filename.replace("\\", "/").rsplit("/", 1)[-1]
    name = name.replace("\x00", "")
    name = _UNSAFE_FILENAME_CHARS.sub("_", name)
    name = name.lstrip(".")
    return name or "upload"


def _row_file_storage(model_instance, storage: Storage | None) -> Storage:
    """The storage a model's files live in: its ``Meta.file_storage``.

    A caller may name it too, and then it must be the same one: a file saved
    to a storage the model does not know is one no delete of the row can
    reach, and removing a path from a storage the file is not in removes
    somebody else's file.
    """
    declared = type(model_instance)._meta.file_storage
    if storage is None:
        return declared
    if storage is not declared:
        raise ValueError(
            f"{type(model_instance).__name__} stores its files in its "
            f"Meta.file_storage ({declared!r}); {storage!r} is another storage, "
            f"which no delete of the row would reach"
        )
    return storage


async def save_uploaded_file(
    model_instance,
    field_name: str,
    content: bytes,
    filename: str,
    storage: Storage | None = None,
    *,
    db: Database | None = None,
) -> str:
    """Save an uploaded file and set the model field to the resulting path.

    Returns the stored file path (relative to storage root). The file goes to
    the model's ``Meta.file_storage`` (``storage``, when given, must be it).

    The file is written NOW, before the row that will reference it, so that a
    committed row never names a file that is not there. Inside a transaction
    — on ``db``, or when that is omitted the one this flow is in, on whichever
    handle it was opened — the write is also taken back if the transaction (or the SAVEPOINT it ran in) rolls
    back: the row that would have referenced the file never lands, and the
    file is deleted instead of left behind with nothing pointing at it. With
    no transaction open, a caller whose row write then fails deletes the file
    itself (:func:`delete_uploaded_file`).
    """
    storage = _row_file_storage(model_instance, storage)
    # Find the field's file metadata directly from the FieldInfo
    field_info = type(model_instance).__dict__.get(field_name)
    policy = field_info.upload_policy if field_info is not None else None
    if policy is not None:
        # The column's policy decides what may be stored, from the name the
        # client gave and the bytes themselves (never a declared type):
        # UploadRefused, a ValueError, before anything is written.
        policy.accept(
            UploadedFile(filename=filename, content_type=OPAQUE_TYPE, _data=content)
        )
    upload_to = (
        field_info.upload_to
        if field_info is not None and field_info.upload_to
        else "uploads/"
    )

    # Reduce the user-supplied filename to a safe basename BEFORE any use: strip
    # directory components (path traversal), null bytes/control chars, and keep a
    # conservative allowlist. The storage layer also confines writes to its root,
    # but the stored name must never carry attacker-chosen path structure.
    filename = _sanitize_upload_filename(filename)

    # Build path: upload_to/filename
    save_path = upload_to + filename
    stored_path = await storage.save(save_path, content)
    target = transaction_db(db)
    if target is not None:
        target.on_rollback(lambda: _discard_file(storage, stored_path))

    # dynamic-attr: assigning a file path onto an arbitrary user model instance's field named by the runtime ``field_name`` string
    setattr(model_instance, field_name, stored_path)
    return stored_path


async def delete_uploaded_file(
    model_instance,
    field_name: str,
    storage: Storage | None = None,
    *,
    db: Database | None = None,
):
    """Delete the file referenced by the model field and clear the field value.

    Inside a transaction — on ``db``, or when that is omitted the one this flow
    is in, on whichever handle it was opened — the file is deleted when the transaction COMMITS, and kept if it
    rolls back: the row still referencing it is exactly what a rollback
    restores, and a file deleted before COMMIT would leave that row pointing
    at nothing. With no transaction open it is deleted now. The field is
    cleared at once either way; it is this instance's value, not the row's.
    """
    storage = _row_file_storage(model_instance, storage)
    # dynamic-attr: reading an arbitrary user model instance's file field named by the runtime ``field_name`` string
    current_path = getattr(model_instance, field_name)
    if current_path:
        await defer_effect(lambda: _discard_file(storage, current_path), db)
    # dynamic-attr: clearing an arbitrary user model instance's file field named by the runtime ``field_name`` string
    setattr(model_instance, field_name, "")


async def _discard_file(storage, path: str) -> None:
    """Delete one stored file; one already gone is what was asked for."""
    with contextlib.suppress(FileNotFoundError, OSError):
        await storage.delete(path)


# ---------------------------------------------------------------------------
# ManyToManyField — descriptor for M2M relations
# ---------------------------------------------------------------------------


class ManyToManyField:
    """Descriptor for many-to-many relationships.

    Creates a junction table and provides async add/remove/all/clear/set methods.

    Usage on the class:
        class Article(Model):
            tags: ClassVar = ManyToManyField("tags")

    Usage on instances:
        await article.tags.add(tag1, tag2)
        await article.tags.remove(tag1)
        all_tags = await article.tags.all()
        await article.tags.clear()
        await article.tags.set([tag1, tag2])

    ``ClassVar`` is the accurate annotation and it is what makes the instance
    usage above work, on an instance that was CONSTRUCTED as well as one that
    was read from a row. This is a non-data descriptor, so an instance
    attribute of the same name shadows it — and a name the model layer takes
    for a field gets exactly that, assigned from its class-level default, which
    for this attribute is the descriptor itself. ``article.tags`` would then be
    the ``ManyToManyField`` rather than the manager it descends to, and
    ``.add`` would not exist on it.

    The junction relation is not a column whatever it was annotated: the
    metaclass exempts it on its own, so an annotation that is merely wrong
    costs a column rather than the relation.
    """

    _is_m2m = True

    def __init__(
        self,
        target: str | type,
        junction_table: str | None = None,
        related_name: str | None = None,
    ):
        if isinstance(target, type):
            meta = target.__dict__.get("_meta")
            if meta is None:
                msg = f"ManyToManyField target {target.__name__} is not a Model class"
                raise TypeError(msg)
            self._target_table_name = meta.table
        else:
            self._target_table_name = target
        self._custom_junction_table = junction_table
        self._related_name = related_name
        # Set during model registration
        self._source_table = None
        self._source_model = None
        self._target_model = None
        self._junction_table = None
        self._source_col = None
        self._target_col = None
        self._field_name = None

    def _configure(self, source_model, field_name):
        """Called by ModelMeta to finalize the M2M configuration."""
        self._source_model = source_model
        self._source_table = source_model._meta.table
        self._field_name = field_name

        # Target model resolution (deferred — model might not be registered yet)
        self._target_model = _get_model_by_table(self._target_table_name)

        # Junction table name
        if self._custom_junction_table:
            self._junction_table = self._custom_junction_table
        else:
            tables = sorted([self._source_table, self._target_table_name])
            self._junction_table = f"{tables[0]}_{tables[1]}"

        # Column names in junction table — derive from table name
        # Strip common prefixes like "test_" and pluralization suffix "s"
        self._source_col = _table_to_fk_col(self._source_table)
        self._target_col = _table_to_fk_col(self._target_table_name)

    def _ensure_target(self):
        """Resolve target model lazily (in case it was registered after us)."""
        if self._target_model is None:
            self._target_model = _get_model_by_table(self._target_table_name)
            if self._target_model is None:
                raise ValueError(
                    f"M2M target table '{self._target_table_name}' not found in model registry"
                )

    def __set_name__(self, owner, name):
        """Called when the descriptor is assigned to a class attribute."""
        self._field_name = name

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        # Return a bound M2M manager for this instance
        self._ensure_target()
        return M2MManager(
            instance=obj,
            source_model=self._source_model or objtype,
            target_model=self._target_model,
            junction_table=self._junction_table,
            source_col=self._source_col,
            target_col=self._target_col,
            field_name=self._field_name,
        )

    @property
    def create_table_sql(self) -> str:
        """SQL to create the junction table."""
        return (
            f"CREATE TABLE IF NOT EXISTS {qi(self._junction_table)} ("
            f"  {qi(self._source_col)} INTEGER NOT NULL,"
            f"  {qi(self._target_col)} INTEGER NOT NULL,"
            f"  PRIMARY KEY ({qi(self._source_col)}, {qi(self._target_col)})"
            f")"
        )


class M2MManager:
    """Bound M2M manager for a specific model instance.

    Provides async CRUD for the M2M junction table.
    """

    def __init__(
        self,
        instance,
        source_model,
        target_model,
        junction_table,
        source_col,
        target_col,
        field_name,
    ):
        self._instance = instance
        self._source_model = source_model
        self._target_model = target_model
        self._junction_table = junction_table
        self._source_col = source_col
        self._target_col = target_col
        self._field_name = field_name

    def _get_source_pk(self):
        # dynamic-attr: reading the source user model instance's PK, whose column name (``pk_field``) is only known at runtime from that model's meta
        return getattr(self._instance, self._source_model._meta.pk_field)

    async def _invalidate(self, db) -> None:
        """Move the junction table's query-cache version after a write to it.

        A cached ``prefetch_related`` result holds the related rows this
        junction selects and is keyed by the junction table's version; a write
        here that does not move it leaves that result serving the old set for
        the whole TTL. Through the one door every write takes, so inside a
        transaction it waits for the commit.
        """
        await invalidate_or_defer(get_query_cache(), self._junction_table, db=db)

    def _get_db(self):
        # Route the junction-table connection the same way the QuerySet /
        # instance paths do — honoring the source model's Meta.database and the
        # write router — so M2M add/remove/clear/set never write to the global
        # default while the model's own rows live in another database. Reads
        # (all/count) share the write connection: always correct, and it keeps
        # a relationship's reads and writes on the same database.
        return _resolve_instance_db(self._source_model, for_write=True)

    async def all(self) -> list[object]:
        """Get all related objects."""
        # Check prefetch cache first
        # dynamic-attr: framework-injected prefetch cache attribute whose name is built from the runtime M2M field name
        cache = getattr(self._instance, f"_{self._field_name}_cache", None)
        if cache is not None:
            return cache

        db = self._get_db()
        source_pk = self._get_source_pk()
        target_table = qi(self._target_model._meta.table)
        target_pk = qi(self._target_model._meta.pk_field)
        junction = qi(self._junction_table)
        target_cols = ", ".join(
            f"{target_table}.{qi(c)}" for c in self._target_model._meta.column_names
        )

        sql = (
            f"SELECT {target_cols} FROM {junction} "
            f"JOIN {target_table} ON {junction}.{qi(self._target_col)} = {target_table}.{target_pk} "
            f"WHERE {junction}.{qi(self._source_col)} = $1"
        )
        rows = await db.query(sql, source_pk)
        return [self._target_model.from_record(row) for row in rows]

    async def add(self, *objects, db=None):
        """Add objects to the M2M relationship (batch INSERT).

        ``db``: the connection to write through (a caller's transaction);
        omitted, the source model's own routing decides (see ``_get_db``).
        """
        if not objects:
            return
        db = db or self._get_db()
        source_pk = self._get_source_pk()
        target_pk_field = self._target_model._meta.pk_field

        # Batch INSERT with multiple VALUES rows in one query.
        # SAFETY: No SQL injection risk — table/column names come from Model._meta
        # (developer-defined, not user input). All values use $N parameterized
        # placeholders, never string interpolation. The f-string constructs only
        # the $N placeholder references (e.g., "$1, $2"), not actual values.
        # dynamic-attr: reading each related user model instance's PK, whose column name (``target_pk_field``) comes from the target model's meta at runtime
        target_pks = [getattr(obj, target_pk_field) for obj in objects]
        value_clauses = []
        params = [source_pk]
        for i, tpk in enumerate(target_pks):
            value_clauses.append(f"($1, ${i + 2})")
            params.append(tpk)
        sql = (
            f"INSERT INTO {qi(self._junction_table)} "
            f"({qi(self._source_col)}, {qi(self._target_col)}) "
            f"VALUES {', '.join(value_clauses)} ON CONFLICT DO NOTHING"
        )
        await db.execute(sql, *params)
        await self._invalidate(db)

        # Invalidate cache
        if hasattr(self._instance, f"_{self._field_name}_cache"):
            object.__delattr__(self._instance, f"_{self._field_name}_cache")

    async def remove(self, *objects, db=None):
        """Remove objects from the M2M relationship (``db`` as for ``add``)."""
        db = db or self._get_db()
        source_pk = self._get_source_pk()
        target_pk_field = self._target_model._meta.pk_field

        for obj in objects:
            # dynamic-attr: reading each related user model instance's PK, whose column name (``target_pk_field``) comes from the target model's meta at runtime
            target_pk = getattr(obj, target_pk_field)
            sql = (
                f"DELETE FROM {qi(self._junction_table)} "
                f"WHERE {qi(self._source_col)} = $1 AND {qi(self._target_col)} = $2"
            )
            await db.execute(sql, source_pk, target_pk)
        await self._invalidate(db)

        if hasattr(self._instance, f"_{self._field_name}_cache"):
            object.__delattr__(self._instance, f"_{self._field_name}_cache")

    async def clear(self, db=None):
        """Remove all M2M relationships for this instance (``db`` as for ``add``)."""
        db = db or self._get_db()
        source_pk = self._get_source_pk()
        sql = (
            f"DELETE FROM {qi(self._junction_table)} WHERE {qi(self._source_col)} = $1"
        )
        await db.execute(sql, source_pk)
        await self._invalidate(db)

        if hasattr(self._instance, f"_{self._field_name}_cache"):
            object.__delattr__(self._instance, f"_{self._field_name}_cache")

    async def set(self, objects, db=None):
        """Replace all M2M relationships with the given objects.

        Uses a transaction to ensure atomic clear+add — if the process
        crashes between clear and add, the transaction rolls back. ``db`` as
        for ``add``: both halves write through the one connection the
        transaction is open on.
        """
        db = db or self._get_db()
        async with db.transaction():
            await self.clear(db=db)
            if objects:
                await self.add(*objects, db=db)

    async def count(self) -> int:
        """Count related objects."""
        db = self._get_db()
        source_pk = self._get_source_pk()
        sql = (
            f"SELECT COUNT(*) FROM {qi(self._junction_table)} "
            f"WHERE {qi(self._source_col)} = $1"
        )
        return await db.query_val(sql, source_pk)


# ---------------------------------------------------------------------------
# Metaclass and metadata
# ---------------------------------------------------------------------------


def _custom_field_columns(model_cls, field_names) -> dict[str, CustomField]:
    """Resolve every column of a model that a CustomField translates.

    A custom field is the one authority on the shape of its column: it names the
    SQL type, it says what a value must look like, and it translates between the
    Python value an attribute holds and the value the column stores. This is
    where the third of those reaches the ORM — the write and hydration paths
    read the returned mapping, so the translation happens on every path and
    happens once.

    ``model_fields`` is what is read, rather than the class's own ``__dict__``,
    because it is already resolved down the MRO and already carries each field's
    ANNOTATION: a field declared on an abstract mixin belongs to every concrete
    subclass, a proxy or STI child declares none of the parent's columns itself
    yet writes and reads all of them, and the annotation is half of the question
    below. The declaration on the class is the fallback for the rare column whose
    annotation did not resolve, which leaves it out of ``model_fields`` while it
    is still a column of the table.

    Which field applies is :func:`_effective_custom_field`'s answer and only its:
    an explicitly attached ``create_field(...)`` field wins, and otherwise a
    field registered for the annotated Python type with ``register_field``
    applies as that type's default. ``_field_to_sql_type`` reads the mapping this
    returns to pick the column's SQL type, so the type a column is CREATED with
    and the form a value is written in are one resolution and cannot disagree —
    which they would the moment the two consulted the registry differently.

    The consequence of resolving here, once, at class creation is that a
    ``register_field`` call has to happen before the model class is defined.
    That is the right way round: a registration that took effect later would
    change what a column stores without changing the column already created for
    it.
    """
    columns: dict[str, CustomField] = {}
    # model_fields is this model's own mapping, populated by the validation
    # metaclass before ModelMeta runs; it is not reflection over a user object.
    declared_fields: dict[str, FieldInfo] = model_cls.model_fields
    for fname in field_names:
        field_info = declared_fields.get(fname)
        if field_info is None:
            # dynamic-attr: metaclass reflection over a user-defined model class
            # whose field name is only known at runtime — the fallback for a
            # column whose annotation did not resolve into model_fields.
            candidate = getattr(model_cls, fname, None)
            if not isinstance(candidate, FieldInfo):
                continue
            field_info = candidate
        custom = _effective_custom_field(field_info)
        if custom is not None:
            columns[fname] = custom
    return columns


def _resolve_enum_coercers(new_class: type) -> None:
    """Set ``__dhi_enum_coercers__``: each enum-annotated field and its enum.

    Fields annotated as Enum or Enum|None must hold enum instances, not the
    raw str/int values pg.zig returns, so ``model.status == SomeEnum.X``
    works; and the field's column holds the enum's values, in their own type
    (see pgtypes.enum_column_type). Runs first thing in class creation,
    because the table's own derivations (a column's type for an acyclic guard,
    a derived CHECK) ask for it before the class is finished.
    """
    enum_coercers: dict[str, type] = {}
    try:
        hints = typing.get_type_hints(new_class)
    # blind-except: best-effort type-hint introspection at class-build time; unresolvable annotations yield no enum coercers rather than failing to define the class.
    except Exception:
        hints = {}
    for fname in new_class.__dhi_field_names__:
        hint = hints.get(fname)
        if hint is None:
            continue
        if isinstance(hint, type) and issubclass(hint, enum.Enum):
            enum_coercers[fname] = hint
            continue
        origin = typing.get_origin(hint)
        if origin is typing.Union or origin is types.UnionType:
            for arg in typing.get_args(hint):
                if (
                    arg is not type(None)
                    and isinstance(arg, type)
                    and issubclass(arg, enum.Enum)
                ):
                    enum_coercers[fname] = arg
                    break
    # An enum column stores its members' values, so the values must share one
    # type a column holds. Asked here, at class creation, so a model whose
    # enum mixes an int and a str is refused where it is declared, not when
    # its table is first created or its first row read back.
    for fname, enum_cls in enum_coercers.items():
        try:
            enum_column_type(enum_cls)
        except TypeError as exc:
            raise TypeError(f"{new_class.__name__}.{fname}: {exc}") from None
    new_class.__dhi_enum_coercers__ = enum_coercers


# The annotation names a sequence resolves to (``_annotation_pg_key``): each is
# a JSONB column unless its declaration names an array type.
_SEQUENCE_ANNOTATIONS: frozenset[str] = frozenset({"list", "tuple", "set", "frozenset"})
# The column types that hold a JSON document, as ``_field_to_sql_type`` spells
# them upper-cased.
_JSON_COLUMN_TYPES: frozenset[str] = frozenset({"JSONB", "JSON"})


def _admits_str(hint: TypeForm[object]) -> bool:
    """Whether a value of annotation ``hint`` may be a ``str``."""
    if isinstance(hint, typing.TypeAliasType):
        hint = hint.__value__
    if hint is str:
        return True
    if isinstance(hint, types.UnionType) or typing.get_origin(hint) is typing.Union:
        return any(_admits_str(member) for member in typing.get_args(hint))
    return False


def _refuse_text_default_for_json_document(
    model_cls: type, fname: str, hint: TypeForm[object]
) -> None:
    """Refuse a str ``db_default`` on a JSON column whose type holds no str.

    A JSON column's DEFAULT is the JSON text of the declared Python value, so
    ``db_default="{}"`` is the JSON STRING ``"{}"``: the column is created
    ``DEFAULT '"{}"'::jsonb``, and a row inserted without the column — the
    case the default exists for — reads back a str where the annotation
    promised a mapping or a list. The declaration names the default in the
    wrong form for its own type, so it is refused here, at class creation, by
    name, rather than found later in a row. An annotation that admits a str
    (``str``, ``JSONValue``, a union with str) may still default to one.
    """
    field_info = model_cls.model_fields.get(fname)
    if field_info is None or not isinstance(field_info.db_default, str):
        return
    if _admits_str(hint):
        return
    if _field_to_sql_type(model_cls, fname).strip().upper() not in _JSON_COLUMN_TYPES:
        return
    raise TypeError(
        f"{model_cls.__name__}.{fname}: db_default for a JSON document column "
        f"is the Python value, e.g. {{}} — not its text "
        f"(got {field_info.db_default!r} for a field declared {hint!r})"
    )


def _setup_from_record_fast_path(new_class: type) -> None:
    """Precompute the from_record() fast-path attributes for a Model class.

    Called from ModelMeta.__new__ after class fields are compiled. Computes:
      - __dhi_from_record_fast__: True when __init__ can be bypassed on DB reads
      - __dhi_enum_coercers__: dict[field_name, enum_cls] for enum coercion
      - __dhi_enum_coercer_items__: tuple of (field_name, enum_cls) for fast iteration
      - __dhi_plain_field_names__: tuple of field names with NO coercion (bulk loop)

    pg.zig already returns natively-typed values (datetime/int/str/float/bool),
    so validator dispatch on DB hydration is pure overhead for simple models.
    The ORM from_record path bypasses __init__ when safe.
    """
    # Fast path eligibility gate
    nested_specs = new_class.__dhi_nested_field_specs__ or ()
    has_nested_model_field = any(spec[7] for spec in nested_specs)
    new_class.__dhi_from_record_fast__ = (
        not new_class.__dhi_has_custom_validators__
        and not new_class.__dhi_needs_post_init__
        and not has_nested_model_field
    )

    enum_coercers = new_class.__dhi_enum_coercers__
    try:
        hints = typing.get_type_hints(new_class)
    # blind-except: best-effort type-hint introspection at class-build time; unresolvable annotations yield no container readers rather than failing to define the class.
    except Exception:
        hints = {}
    # A container column whose elements are stored in another form than they
    # are read as — a JSONB `dict[str, Status]`, a `list[Decimal]`, a
    # `set[str]` — is read back through the container coercer its field's
    # validator uses, so a hydrated row holds members, Decimals and a set, as
    # the row that was written did. On write a JSON column is bound as its
    # JSON form (a JSON column takes only JSON values), keyed by the dict key
    # type whose text it spells; an array column (an explicit ``db_type`` of
    # ``…[]``) takes the elements as they are, and a set or tuple as the list
    # the driver spells as an array. A sequence declared over any other column
    # type is refused here, by name: nothing reads a list back out of text.
    container_readers: dict[str, Coerce] = {}
    container_writers: dict[str, type | None] = {}
    array_sequences: set[str] = set()
    meta = new_class._meta
    for fname in new_class.__dhi_field_names__:
        hint = hints.get(fname)
        if (
            hint is None
            or fname in enum_coercers
            or fname not in meta.fields
            or fname in meta.custom_field_columns
        ):
            continue
        _refuse_text_default_for_json_document(new_class, fname, hint)
        is_sequence = _annotation_pg_key(hint) in _SEQUENCE_ANNOTATIONS
        stored = stored_container(hint)
        if stored is None and not is_sequence:
            # A JSON column a str may reach (``str``, ``JSONValue``, a union
            # with str) is written through the JSON writer, which binds a
            # string as its JSON text.
            if (
                _admits_str(hint)
                and _field_to_sql_type(new_class, fname).strip().upper()
                in _JSON_COLUMN_TYPES
            ):
                container_writers[fname] = None
            continue
        column_type = _field_to_sql_type(new_class, fname).strip().upper()
        if column_type in _JSON_COLUMN_TYPES:
            if stored is not None:
                container_readers[fname] = stored.read
                container_writers[fname] = stored.key_type
        elif column_type.endswith("[]"):
            if stored is not None:
                container_readers[fname] = stored.read
                array_sequences.add(fname)
        elif is_sequence and not column_type.startswith("VECTOR"):
            raise TypeError(
                f"{new_class.__name__}.{fname} is declared {hint!r} over a "
                f"{column_type} column, which cannot give the sequence back; "
                "a sequence is a JSONB column (the default) or a PostgreSQL "
                "array named by its type (db_type='integer[]')"
            )
    new_class.__dhi_container_reader_items__ = tuple(container_readers.items())
    new_class.__dhi_container_writers__ = container_writers
    # Every column a writer translates on its way to the wire: the JSON ones
    # and the array ones (``stored_container_value`` tells them apart).
    new_class.__dhi_stored_container_columns__ = frozenset(
        container_writers
    ) | frozenset(array_sequences)
    new_class.__dhi_plain_field_names__ = tuple(
        f
        for f in new_class.__dhi_field_names__
        if f not in enum_coercers and f not in container_readers
    )
    new_class.__dhi_enum_coercer_items__ = tuple(enum_coercers.items())
    # Precomputed frozenset of field names, for the membership tests that ask
    # whether a key is a field. Not what from_record copies per row — see
    # below.
    new_class.__dhi_field_names_set__ = frozenset(new_class.__dhi_field_names__)
    # The same names as a TUPLE, and this is the one a hydrated row copies into
    # its own __pydantic_fields_set__. Building that set out of the frozenset
    # reuses the stored hashes and is cheaper on one thread, but a set built
    # from a shared frozenset takes the frozenset's lock, so every thread
    # hydrating a row of any result set queued behind one object: measured at
    # 0.66x across twenty-four threads, against 6.05x for the identical set
    # built from a shared tuple, which has no lock to take. The re-hashing the
    # comment here used to warn about is the cheaper half by a wide margin.
    new_class.__dhi_field_names_tuple__ = tuple(new_class.__dhi_field_names__)

    # --- from_validated_data() plan -------------------------------------
    # Every optional field, as (name, default, default_factory, default_is_
    # mutable). from_validated_data walks this once per row to fill the keys a
    # caller-supplied dict did not carry — the only part of __init__ that is
    # NOT redundant once a batch validator has already accepted the row.
    new_class.__dhi_construct_defaults__ = tuple(
        (name, default, default_factory, isinstance(default, (list, dict, set)))
        for (
            name,
            required,
            default,
            default_factory,
            _alias,
            _validator,
            _field_info,
        ) in new_class.__dhi_fast_fields__
        if not required
    )
    # Constructing without re-validating is only equivalent to __init__ when
    # __init__ has nothing else to do: no custom validators or post_init hooks
    # or nested models (the from_record gate), no field alias to map a foreign
    # key name onto (the batch validator keys on field names), and `extra`
    # left at "ignore" so surplus keys are dropped rather than rejected or
    # stashed on __pydantic_extra__.
    new_class.__dhi_bulk_construct_fast__ = (
        new_class.__dhi_from_record_fast__
        and new_class.__dhi_extra_mode_int__ == 0
        and not any(spec[4] for spec in new_class.__dhi_fast_fields__)
    )


def _pin_model_class(new_class: type) -> None:
    """Pin a finished model class, its MRO and the tables its class body holds.

    A model is the most type-tested object in the platform. Every serializer
    getter asks ``isinstance(row, dict)`` before it reads a field and gets False
    from a model instance, which walks this class's ``__mro__``; every read of a
    field the row did not load falls through to the class; every ``Model.objects``
    or ``Model.from_record`` reaches the class itself. All of those read objects
    that belong to the class statement, and on the free-threaded interpreter an
    unpinned shared object costs a contended reference count per read — six per
    row in the serializer's case, which is where the serializer's ceiling was.

    The lifetime this asserts is already guaranteed: every class that reaches
    here has just been put in the model registry (``query._model_registry``),
    which is a module-level table that is never emptied, so a model class
    already lives for the process whether it is pinned or not. Pinning adds no
    lifetime — it removes reference counting from the reads.

    ``pin_class`` reaches tuples, frozensets, dicts, strings and numbers in the
    class dict and stops there, because an arbitrary instance sitting in a class
    body is not necessarily process-lifetime. ``_meta`` is: it is built inside
    this metaclass, once, from the class statement, and it is read on the way to
    every query. So it is pinned here, by name, along with the tables it holds —
    see :func:`_pin_table_meta`. ``objects`` is the same kind of object for the
    same reason, and it is what every chain a handler writes starts at — see
    :func:`hyperdjango.query.pin_manager_queryset`.
    """
    pin_class(new_class)
    # ``from_record`` is reached off the base once per hydrated ROW, and a
    # classmethod is an ordinary object — the deferred reference counting a
    # plain function gets stops at the wrapper. See :func:`pin_descriptors`.
    pin_descriptors(new_class)
    _pin_table_meta(new_class._meta)
    pin_manager_queryset(new_class.objects)


def _pin_table_meta(meta: TableMeta) -> None:
    """Pin a model's ``TableMeta`` and every process-lifetime table on it.

    ``Model._meta`` is the ORM's per-query fan-out point. Compiling a SELECT
    reads it for the table name and the cache key; ``filter()`` reads
    ``custom_field_columns`` once per call and ``column_names`` once per
    ``pk``-alias test; hydration reads ``custom_field_columns`` once per ROW;
    ``save()`` reads the memoized write-SQL tables. Every one of those is a read
    of an object shared by all twenty-four server threads, and on the
    free-threaded interpreter that is a contended reference count rather than a
    free load.

    All of it is decided while the class statement runs and none of it is ever
    replaced, so all of it satisfies the lifetime rule. The two memoized column
    tuples are the exception that has to be handled where they are computed, not
    here: they are filled lazily and dropped again by
    ``invalidate_column_cache()`` when STI injects a discriminator into a parent
    that was already built, so the properties pin what they memoize and a
    recomputed tuple is pinned too. The set that creates is bounded by the model
    registry times the number of STI children declared in the program text.

    The two write-SQL tables are pinned here as tables and filled later, so
    what they HOLD is pinned where it is stored rather than here — see
    :func:`_store_write_template` and :data:`_WRITE_SQL_PIN_MAX`. Their keys
    and entries are not a population path a request controls: ``save()`` takes
    no column argument, so a model's keys are its own column set plus the
    ``only()``/``defer()`` and ``db_default`` shapes its program text names,
    and the ceiling states that bound rather than trusting it.
    """
    immortal(meta)
    immortal(meta.table)
    immortal(meta.cache_key_prefix)
    immortal(meta.pk_field)
    immortal(meta.auto_field)
    immortal(meta.change_token)
    immortal(meta.database)
    immortal(meta.sti_column)
    immortal(meta.sti_type)
    immortal(meta.fields)
    immortalize_values(meta.fields)
    immortal(meta.custom_field_columns)
    immortalize_values(meta.custom_field_columns)
    immortal(meta.sti_child_fields)
    immortalize_values(meta.sti_child_fields)
    immortal(meta.sti_types)
    immortal(meta.excluded_fields)
    immortal(meta.vector_columns)
    immortal(meta.timestamptz_columns)
    immortal(meta.parents)
    immortal(meta.indexes)
    immortal(meta.constraints)
    immortal(meta.counters)
    immortal(meta.balances)
    # QuerySet.search() reads the spec, and renders its fields and weights,
    # on every search it compiles.
    immortal(meta.search)
    if meta.search is not None:
        immortal(meta.search.fields)
        immortal(meta.search.weights)
        immortal(meta.search.trigram)
    immortal(meta.unique_together)
    immortal(meta.uniques)
    immortal(meta.nulls_not_distinct)
    immortal(meta.hash_partition)
    immortal(meta._insert_sql_cache)
    immortal(meta._update_sql_cache)
    immortal(meta.condition_keys)
    immortal(meta.race_safe_lookups)
    # Forces the memo now, on the thread that built the class, so the first
    # request does not race to compute it — and the property pins what it
    # stores, so this one is pinned.
    immortal(meta.column_names)
    immortal(meta.writable_columns)


class STIQuerySet(QuerySet):
    """The queryset of a model that shares its parent's table.

    A single-table child is told apart from its siblings by one column, so
    every query it compiles carries ``discriminator = 'child'`` on top of
    whatever the caller filtered by. The three hooks below are what put it
    there, and all three run per QUERY — on every SELECT, COUNT, UPDATE and
    DELETE the child ever compiles.

    Which is why nothing in them reaches a shared object. The discriminator is
    a property of the CLASS, so the class carries it: the metaclass builds one
    subclass of this per single-table model and writes the column, the value,
    the ready-made WHERE template and the ready-made cache key into its class
    dict, where ``pin_class`` makes them immortal. A call reads them off
    ``type(self)`` — the class the instance already carries — and the base is
    named rather than reached through a zero-argument ``super()``, whose
    ``__class__`` closure cell is one object every thread in the process shares
    and cannot be pinned.

    Naming ``QuerySet`` is exact here rather than a shortcut: the per-model
    subclass lists this class LAST among its bases, after the parent's mixin
    querysets (see :func:`_sti_queryset_bases`), so every mixin hook runs first
    and reaches this one through its own ``super()`` chain, and ``QuerySet`` is
    the only implementation that can follow this class on any MRO it appears
    in.
    """

    #: The discriminator column, and the value this child's rows carry. Written
    #: by ``ModelMeta`` into the per-model subclass, never onto this class.
    _sti_column: typing.ClassVar[str]
    _sti_type: typing.ClassVar[str]
    #: ``"col" = {}``, the identifier already quoted — the template the WHERE
    #: node takes, built once instead of per query.
    _sti_where_template: typing.ClassVar[str]
    #: This queryset's contribution to the compiled-SQL cache key, for the same
    #: reason: one tuple built at class creation instead of per query.
    _sti_mixin_key: typing.ClassVar[tuple[str, str, str]]

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        cls = type(self)
        root = QuerySet._build_where_tree(self, table_alias, join_aliases)
        # A query that JOINs (``select_related``) passes the base table's
        # alias, and the discriminator must name it: a joined table with a
        # column of the same name — ``type`` is a common one — makes the bare
        # column ambiguous and PostgreSQL refuses the statement.
        template = cls._sti_where_template
        if table_alias is not None:
            template = f"{qi(table_alias)}.{template}"
        root.children.append(WhereNode(template=template, bind_values=[cls._sti_type]))
        return root

    def _mixin_cache_key(self):
        return type(self)._sti_mixin_key + QuerySet._mixin_cache_key(self)

    def _collect_mixin_params(self, params):
        QuerySet._collect_mixin_params(self, params)
        params.append(type(self)._sti_type)


def _mixin_querysets_of(bases: tuple[type, ...]) -> list[type]:
    """The queryset classes the abstract mixins among ``bases`` bring, in listing order.

    A mixin says which queryset filters its rows through a ``_queryset_class``
    class attribute. A concrete model among the bases is not a mixin: the
    attribute it answers is one of ITS mixins', reached by inheritance, and
    what it actually composed is read off its manager instead — see
    :func:`_sti_queryset_bases`. ``QuerySet`` itself adds nothing and a class
    listed twice is kept once.
    """
    found: list[type] = []
    for base in bases:
        if base is Model:
            continue
        if isinstance(base, ModelMeta) and not base._meta.abstract:
            continue
        # dynamic-attr: probing a mixin for the optional framework ``_queryset_class`` marker (defined or inherited on mixins like TenantMixin/SoftDeleteMixin)
        qs_cls = getattr(base, "_queryset_class", None)
        if qs_cls is not None and qs_cls is not QuerySet and qs_cls not in found:
            found.append(qs_cls)
    return found


def _sti_queryset_bases(parent: type, bases: tuple[type, ...] = ()) -> tuple[type, ...]:
    """The bases of a single-table child's queryset class.

    A child shares its parent's table, so it is filtered by everything the
    parent is filtered by — soft-delete, current-version, tenant scope, any
    queryset an application's mixin brought — and then by its discriminator.
    An STI child of a tenant-scoped parent is therefore tenant-scoped: same
    column, same fail-closed rule with no tenant active, same ``unscoped()``.

    A mixin the child lists itself — ``class Sub(SoftDeleteMixin, Acct)`` —
    filters the child as well: its column is on the table (the child's own
    fields carry it) and its hook has to run on the child's queries, or
    ``Sub.objects`` hands back the rows the mixin exists to hide. The child's
    own mixin querysets come first, in the order the child lists them, then
    the parent's; one already composed into the parent's is not listed again,
    which would also make the method resolution order impossible.

    The parent's composition is read off the class of its manager, which is
    what the parent actually queries through: a concrete parent that listed
    two queryset mixins holds a class composed from both, while its
    ``_queryset_class`` attribute resolves to the first mixin only. When the
    parent is itself a single-table child, its manager class is its own
    discriminator layer over its mixin part; the mixin part is kept and the
    layer dropped, because two discriminator layers would AND the parent's
    row type with the child's and match no row at all.

    The mixin part goes FIRST and :class:`STIQuerySet` last. The mixin hooks
    chain through ``super()``; the discriminator hooks name ``QuerySet``
    directly, so a discriminator placed first would end the chain before any
    mixin ran. In this order the WHERE tree gets the caller's conditions, then
    the discriminator, then each mixin's clause as the chain unwinds, and
    ``_collect_mixin_params`` appends in exactly that order — the
    compiled-SQL cache's hit path binds what the tree it cached bound.

    The class this builds is pinned with the model (``pin_manager_queryset``
    pins the manager's class and its MRO), as the concrete branch's composed
    class is.
    """
    parent_qs = type(parent.objects)
    if issubclass(parent_qs, STIQuerySet):
        mixin_part = tuple(b for b in parent_qs.__bases__ if b is not STIQuerySet)
    elif parent_qs is QuerySet:
        mixin_part = ()
    else:
        mixin_part = (parent_qs,)
    child_part = tuple(
        qs_cls
        for qs_cls in _mixin_querysets_of(bases)
        if not any(issubclass(composed, qs_cls) for composed in mixin_part)
    )
    return (*child_part, *mixin_part, STIQuerySet)


def _sti_table_owner(model: type) -> type:
    """The model that owns ``model``'s table — the one ``hyper setup`` creates it from.

    Walks up the parents while a parent holds the same table, so a
    single-table child at any depth (root → mid → leaf → …) answers the root.
    It is the same rule :meth:`ModelExtractor.extract_all` uses to pick the
    one model a table's schema is read from: the class whose parents do not
    already hold its table.
    """
    owner = model
    while True:
        table = owner._meta.table
        for parent in owner._meta.parents:
            if parent._meta.table == table:
                owner = parent
                break
        else:
            return owner


def _sti_child_column_sql_type(
    declaring_cls: type, field_name: str, field_meta: FieldMeta
) -> str:
    """The SQL type of a single-table child's own column on the shared table.

    One answer for the CREATE TABLE and for the class-creation conflict check,
    so the two cannot disagree about what "the same column" means.
    """
    field_obj = _declared_column(declaring_cls, field_name)
    if field_meta.foreign_key:
        return _fk_column_sql_type(field_meta.foreign_key, field_obj)
    if field_meta.primary_key and field_meta.auto:
        return _auto_pk_sql_type(field_obj)
    return _field_to_sql_type(declaring_cls, field_name)


def _refuse_conflicting_sti_columns(
    owner: type, child: type, own_fields: dict[str, FieldMeta]
) -> None:
    """Refuse a child column whose name is already on the shared table as another type.

    A single-table hierarchy has ONE table, so every class in it that declares
    a column of a given name is declaring the same column. Two sibling branches
    that both declare ``size`` — one as ``int``, one as ``str`` — used to leave
    whichever class was defined last as the column's author: the table got that
    type and the other branch's writes and reads went through a column of a type
    it never declared. The same name with the same type is one column shared by
    both branches and stays allowed; a different type is refused here, naming
    both classes, before the child's metadata or the owner's is touched.

    The owner's own columns are on the table too, and a child redeclaring one
    of them is declaring that column. Checking only the other branches' names
    let ``name: int`` on a child of a root with ``name: str`` through: the
    child was silently handed the root's TEXT column while its own field table
    said INTEGER, so its writes were coerced or refused by PostgreSQL and its
    reads came back as a type it never declared. The same type is the root's
    column, shared; a different one is refused exactly like two branches.

    Types are only resolved for a name that is already on the table, so the
    common case — every child column new — resolves nothing at class creation.
    """
    owner_fields = owner._meta.fields
    registered = owner._meta.sti_child_fields
    for field_name, field_meta in own_fields.items():
        owned = owner_fields.get(field_name)
        if owned is not None:
            other_cls, other_meta = owner, owned
        else:
            existing = registered.get(field_name)
            if existing is None:
                continue
            other_cls, other_meta = existing
        theirs = _sti_child_column_sql_type(other_cls, field_name, other_meta)
        ours = _sti_child_column_sql_type(child, field_name, field_meta)
        if theirs != ours:
            raise TypeError(
                f"single-table models {other_cls.__qualname__} and "
                f"{child.__qualname__} both declare column {field_name!r} on "
                f"table {owner._meta.table!r}, as {theirs} and {ours}; a shared "
                f"table has one column per name — rename one or declare both "
                f"with the same type"
            )


def _register_sti_child_columns(
    owner: type, child: type, own_fields: dict[str, FieldMeta]
) -> None:
    """Record a single-table child's own columns on the table's owner, in declaration order.

    The owner's ``sti_child_fields`` is what ``generate_ddl_for_model`` and
    ``ModelExtractor.extract`` read to put child columns on the shared table,
    and both are asked of the owner only. Recording on the IMMEDIATE parent
    was right for a two-level hierarchy, where the parent is the owner, and
    wrong one level further down: a grandchild's columns landed on the middle
    class, which no DDL is generated from, so the table was created without
    them and the grandchild's first INSERT named a column that did not exist.

    A column the owner already has (one the child redeclares) is the owner's
    column; a name another branch registered first keeps that first entry —
    :func:`_refuse_conflicting_sti_columns` has already refused either if
    the types differ. The entry is pinned: the owner's table was pinned when the
    owner was built, and entries a later child adds are pinned as they land.
    """
    meta = owner._meta
    for field_name, field_meta in own_fields.items():
        if field_name in meta.fields or field_name in meta.sti_child_fields:
            continue
        entry = (child, field_meta)
        immortal(entry)
        meta.sti_child_fields[field_name] = entry


def _owner_sti_type(owner: type) -> str:
    """The discriminator a single-table hierarchy's owner carries.

    The owner is an ordinary concrete model until its first child is
    declared; that is when its value is filled in, and before it the answer
    is the one the metaclass is about to give it — ``Meta.sti_type`` or the
    lowercased class name, as for every child.
    """
    owner_type = owner._meta.sti_type
    if owner_type is not None:
        return owner_type
    # dynamic-attr: the owner's inner ``Meta`` and its ``sti_type`` are both optional
    owner_meta = getattr(owner, "Meta", None)
    # dynamic-attr: ``sti_type`` is an optional override on the user-defined Meta class
    return getattr(owner_meta, "sti_type", owner.__name__.lower())


def _refuse_duplicate_sti_type(owner: type, child: type, sti_type: str) -> None:
    """Refuse a second class claiming a discriminator value already on the table.

    A row's discriminator is the only thing saying which class it is. Two
    classes of one table sharing a value each read the other's rows as their
    own, and a fixture or a root query cannot tell which class a row belongs
    to. Refused naming both classes, before anything is recorded.
    """
    claimed = dict(owner._meta.sti_types)
    if not claimed:
        claimed[_owner_sti_type(owner)] = owner
    other = claimed.get(sti_type)
    if other is not None:
        raise TypeError(
            f"single-table models {other.__qualname__} and {child.__qualname__} "
            f"both use discriminator {sti_type!r} on table "
            f"{owner._meta.table!r}; each class of a shared table needs its own"
        )


def _register_sti_type(owner: type, child: type) -> None:
    """Record ``child`` (and, with the first child, the owner) under its discriminator."""
    types = owner._meta.sti_types
    if not types:
        owner_type = owner._meta.sti_type
        immortal(owner_type)
        types[owner_type] = owner
    child_type = child._meta.sti_type
    immortal(child_type)
    types[child_type] = child


#: The Meta options that describe a TABLE rather than one class on it. A proxy
#: or a single-table child shares its parent's table, so it takes these from
#: the parent, and one that declares a different value is refused — the table
#: has one name, one logging mode, one database, one trigger set.
_SHARED_TABLE_OPTIONS: tuple[str, ...] = (
    "table",
    "unlogged",
    "append_only",
    "change_token",
    "hash_partition",
    "database",
    "acyclic_parent",
    "write_authority",
    "file_storage",
    "storage",
    "comment",
)


def _acyclic_option(value: AcyclicParent | str | None) -> AcyclicParent | None:
    """``Meta.acyclic_parent`` as declared — a column name or an
    :class:`AcyclicParent` — in its one stored shape."""
    if value is None or isinstance(value, AcyclicParent):
        return value
    if isinstance(value, str):
        return AcyclicParent(value)
    raise TypeError(
        f"Meta.acyclic_parent names the parent column (a str) or is an "
        f"AcyclicParent(...), got {type(value).__name__}: {value!r}"
    )


@dataclass(frozen=True, slots=True)
class _TableOptions:
    """A model's table-level declarations, as :func:`_build_table_meta` takes them.

    For a concrete model they are read from its ``Meta``; for a proxy or a
    single-table child they are the parent's, the same objects, because they
    describe the one table the classes share.
    """

    table: str
    unlogged: bool = False
    append_only: bool = False
    change_token: str | None = None
    hash_partition: HashPartition | None = None
    database: str | None = None
    acyclic_parent: AcyclicParent | None = None
    write_authority: WriteAuthority | None = None
    column_freeze: ColumnFreeze | None = None
    balanced_by: JournalBalance | None = None
    file_storage: Storage | None = None
    cache_ttl_seconds: int | None = None
    # The name the model's default permissions are scoped by (``add_<name>`` …),
    # when it is not the class name lowercased: ``auth.permissions.model_perm_name``.
    permission_name: str | None = None
    unique_together: list[tuple[str, ...]] = field(default_factory=list)
    indexes: list[Index] = field(default_factory=list)
    constraints: list[TableConstraint] = field(default_factory=list)
    uniques: tuple[Unique, ...] = ()
    nulls_not_distinct: frozenset[tuple[str, ...]] = frozenset()
    counters: tuple[CounterCache, ...] = ()
    balances: tuple[BalanceCache, ...] = ()
    search: SearchSpec | None = None
    storage: TableStorage | None = None
    comment: str | None = None
    functions: tuple[SqlFunction, ...] = ()
    views: tuple[SqlView, ...] = ()
    sql_triggers: tuple[SqlTrigger, ...] | None = None


def _meta_sql_triggers(meta: type | None) -> tuple[SqlTrigger, ...] | None:
    """The ``Meta.triggers`` a class declares, or None when it declares none
    (then the table's application triggers are not the model's to manage)."""
    # dynamic-attr: optional ``triggers`` on the user-defined Meta class
    declared = getattr(meta, "triggers", None)
    return None if declared is None else validate_triggers(declared, "Meta.triggers")


def _meta_functions(meta: type | None) -> tuple[SqlFunction, ...]:
    """The ``Meta.functions`` a class declares (``hyperdjango.schema_objects``)."""
    # dynamic-attr: optional ``functions`` on the user-defined Meta class
    declared = getattr(meta, "functions", ())
    return validate_functions(declared, "Meta.functions")


def _meta_views(meta: type | None) -> tuple[SqlView, ...]:
    """The ``Meta.views`` a class declares (``hyperdjango.schema_objects``)."""
    # dynamic-attr: optional ``views`` on the user-defined Meta class
    declared = getattr(meta, "views", ())
    return validate_views(declared, "Meta.views")


def _meta_comment(meta: type | None) -> str | None:
    """The ``Meta.comment`` a class declares: its table's COMMENT ON TABLE."""
    # dynamic-attr: optional ``comment`` on the user-defined Meta class
    declared = getattr(meta, "comment", None)
    return None if declared is None else validate_comment(declared, "Meta.comment")


def _meta_storage(meta: type | None) -> TableStorage | None:
    """The ``Meta.storage`` a class declares, a :class:`TableStorage` or None."""
    # dynamic-attr: optional ``storage`` on the user-defined Meta class
    declared = getattr(meta, "storage", None)
    if declared is not None and not isinstance(declared, TableStorage):
        raise TypeError(
            f"Meta.storage is a TableStorage(...), got {type(declared).__name__}: "
            f"{declared!r}"
        )
    return declared


def _meta_search(meta: type | None) -> SearchSpec | None:
    """The ``Meta.search`` a class declares, a :class:`SearchSpec` or None."""
    # dynamic-attr: optional ``search`` on the user-defined Meta class
    declared = getattr(meta, "search", None)
    if declared is not None and not isinstance(declared, SearchSpec):
        raise TypeError(
            f"Meta.search is a SearchSpec(...), got {type(declared).__name__}: "
            f"{declared!r}"
        )
    return declared


def _search_indexes(table: str, spec: SearchSpec) -> list[Index]:
    """The GIN indexes a ``Meta.search`` gives its table: one over the very
    vector ``QuerySet.search()`` compares, and one ``gin_trgm_ops`` index per
    trigram column over the column its fuzzy match names, so the planner can
    serve both halves of the match."""
    return [
        Index(
            expressions=(spec.index_expression(),),
            using="gin",
            name=spec.index_name(table),
        ),
        *(
            Index(
                fields=(column,),
                using="gin",
                opclasses=(TRIGRAM_OPCLASS,),
                name=spec.trigram_index_name(table, column),
            )
            for column in spec.trigram
        ),
    ]


def _meta_balanced_by(meta: type | None) -> JournalBalance | None:
    """The ``Meta.balanced_by`` a class declares, a :class:`JournalBalance` or None."""
    # dynamic-attr: optional ``balanced_by`` on the user-defined Meta class
    declared = getattr(meta, "balanced_by", None)
    if declared is not None and not isinstance(declared, JournalBalance):
        raise TypeError(
            f"Meta.balanced_by is a JournalBalance(...), got "
            f"{type(declared).__name__}: {declared!r}"
        )
    return declared


def _indexed_leading_columns(meta: TableMeta) -> frozenset[str]:
    """The columns some plain btree index of the table leads with: a key,
    ``Field(index=True)``/``unique=True``, ``Meta.unique_together`` or a
    ``Meta.indexes`` entry with no predicate."""
    leading = {
        name
        for name, fmeta in meta.fields.items()
        if fmeta.primary_key or fmeta.index or fmeta.unique
    }
    leading.update(together[0] for together in meta.unique_together if together)
    leading.update(
        idx.fields[0].lstrip("-")
        for idx in meta.indexes
        if idx.fields and idx.using == "btree" and idx.where is None
    )
    return frozenset(leading)


def _meta_counters(meta: type | None) -> tuple[CounterCache, ...]:
    """The ``Meta.counters`` a class declares, each a :class:`CounterCache`."""
    # dynamic-attr: optional ``counters`` on the user-defined Meta class
    declared = tuple(getattr(meta, "counters", ()))
    for item in declared:
        if not isinstance(item, CounterCache):
            raise TypeError(
                f"Meta.counters holds CounterCache(...) declarations, got "
                f"{type(item).__name__}: {item!r}"
            )
    return declared


def _meta_balances(meta: type | None) -> tuple[BalanceCache, ...]:
    """The ``Meta.balances`` a class declares, each a :class:`BalanceCache`."""
    # dynamic-attr: optional ``balances`` on the user-defined Meta class
    declared = tuple(getattr(meta, "balances", ()))
    for item in declared:
        if not isinstance(item, BalanceCache):
            raise TypeError(
                f"Meta.balances holds BalanceCache(...) declarations, got "
                f"{type(item).__name__}: {item!r}"
            )
    return declared


def _declared_table_options(
    meta: type | None,
    table: str,
    inherited_indexes: list[Index],
    inherited_constraints: list[TableConstraint],
    inherited_uniques: tuple[Unique, ...] = (),
) -> _TableOptions:
    """The table options a concrete model's ``Meta`` declares.

    Inherited abstract indexes and constraints come first, then the class's
    own, so a concrete model can still add to what its mixins declared.
    A ``Meta.search`` adds its GIN indexes after them. ``Unique`` keys in
    ``Meta.constraints`` join ``unique_together`` (the one list every reader of
    the table's keys walks), and those declared ``nulls_distinct=False`` are
    named in ``nulls_not_distinct``.
    """
    uniques = inherited_uniques + _meta_uniques(meta)
    unique_together = _unique_keys_of(
        table,
        # dynamic-attr: optional ``unique_together`` on the user-defined Meta class
        getattr(meta, "unique_together", []),
        uniques,
    )
    search = _meta_search(meta)
    search_indexes = [] if search is None else _search_indexes(table, search)
    return _TableOptions(
        table=table,
        # dynamic-attr: optional ``unlogged`` flag on the user-defined Meta class
        unlogged=getattr(meta, "unlogged", False),
        # dynamic-attr: optional ``append_only`` flag on the user-defined Meta class
        append_only=getattr(meta, "append_only", False),
        # dynamic-attr: optional token column declared by the user-defined Meta class
        change_token=getattr(meta, "change_token", None),
        # dynamic-attr: optional fixed hash layout on the user-defined Meta class
        hash_partition=getattr(meta, "hash_partition", None),
        # dynamic-attr: optional ``database`` routing name on the user-defined Meta class
        database=getattr(meta, "database", None),
        # dynamic-attr: optional hierarchy declaration on the user-defined Meta class
        acyclic_parent=_acyclic_option(getattr(meta, "acyclic_parent", None)),
        write_authority=normalize_write_authority(
            # dynamic-attr: optional one-writer declaration on the user-defined Meta class
            getattr(meta, "write_authority", None),
            f"Meta.write_authority of table {table!r}",
        ),
        column_freeze=declared_column_freeze(meta, f"table {table!r}"),
        balanced_by=_meta_balanced_by(meta),
        # dynamic-attr: optional storage of the files the table's FileField columns name, on the user-defined Meta class
        file_storage=getattr(meta, "file_storage", None),
        # dynamic-attr: optional ``cache_ttl_seconds`` on the user-defined Meta class
        cache_ttl_seconds=getattr(meta, "cache_ttl_seconds", None),
        # dynamic-attr: optional ``permission_name`` on the user-defined Meta class
        permission_name=getattr(meta, "permission_name", None),
        unique_together=unique_together,
        # dynamic-attr: optional ``indexes`` on the user-defined Meta class
        indexes=inherited_indexes + list(getattr(meta, "indexes", [])) + search_indexes,
        constraints=inherited_constraints + _meta_constraints(meta),
        uniques=uniques,
        nulls_not_distinct=frozenset(u.fields for u in uniques if not u.nulls_distinct),
        counters=_meta_counters(meta),
        balances=_meta_balances(meta),
        search=search,
        storage=_meta_storage(meta),
        comment=_meta_comment(meta),
        functions=_meta_functions(meta),
        views=_meta_views(meta),
        sql_triggers=_meta_sql_triggers(meta),
    )


def _scoped_unique_keys(
    declared: list[tuple[str, ...]],
    row_scope: str | None,
    fields: dict[str, FieldMeta],
    pk_field: str,
    shares_table: bool,
) -> list[tuple[str, ...]]:
    """The table's unique keys, with ``(row scope, key)`` added for a
    row-scoped table (``TenantMixin``: ``tenant_id``) keyed by one column.

    That key is what a row-scoped child's foreign key references —
    ``(tenant_id, parent_id) REFERENCES parent (tenant_id, id)``
    (:func:`foreign_key_scope`) — so the database itself refuses a row of one
    organization that names another's. It is unique already (the key is), so
    adding it refuses nothing; a table that declares the same column set
    keeps its own declaration.
    """
    if (
        shares_table
        or row_scope is None
        or row_scope not in fields
        or pk_field == row_scope
        or sum(1 for f in fields.values() if f.primary_key) > 1
    ):
        return declared
    key = (row_scope, pk_field)
    if any(frozenset(existing) == frozenset(key) for existing in declared):
        return declared
    return [*declared, key]


def foreign_key_scope(model_cls: type, field_name: str) -> str | None:
    """The row-scope column a foreign key is keyed together with, or None.

    A row-scoped model's foreign key to a model scoped by the same column
    (``TenantMixin`` → ``TenantMixin``) is ``(tenant_id, column) REFERENCES
    parent (tenant_id, key)``, never ``column REFERENCES parent (key)``: the
    single-column key accepts a row of organization A naming organization B's
    parent, which no scoped manager can see and every cascade would cross.
    None for every other foreign key — to an unscoped table, to a named
    column (``"table.column"``), to a table not in the registry, or to one
    keyed by several columns (it carries no ``(scope, key)`` unique).
    """
    meta = model_cls._meta
    scope = meta.row_scope_column
    target = meta.fields[field_name].foreign_key
    if scope is None or not target or "." in target or field_name == scope:
        return None
    parent = _model_registry.get(target)
    if parent is None:
        return None
    parent_meta = parent._meta
    if parent_meta.row_scope_column != scope:
        return None
    key = frozenset((scope, parent_meta.pk_field))
    if not any(frozenset(k) == key for k in parent_meta.unique_together):
        return None
    return scope


def _unique_keys_of(
    table: str,
    declared_together: Iterable[Sequence[str]],
    uniques: Sequence[Unique],
) -> list[tuple[str, ...]]:
    """Every composite UNIQUE key of the table, as column tuples: each
    ``Meta.unique_together`` entry, then each ``Unique`` in ``Meta.constraints``.

    A column set declared twice is refused: the framework names a UNIQUE by its
    columns (PostgreSQL's ``<table>_<cols>_key``), so two declarations of one
    set are one constraint, and when they disagree about NULLs neither can be
    what the table holds.
    """
    keys: list[tuple[str, ...]] = []
    seen: dict[frozenset[str], tuple[str, ...]] = {}
    for key in (*(tuple(t) for t in declared_together), *(u.fields for u in uniques)):
        members = frozenset(key)
        if members in seen:
            raise TypeError(
                f"table {table!r} declares the unique key {key!r} twice (also as "
                f"{seen[members]!r}); a column set is one UNIQUE constraint — "
                f"declare it once, as Unique(fields=..., nulls_distinct=...) when "
                f"its NULL rule matters"
            )
        seen[members] = key
        keys.append(key)
    return keys


def _meta_constraints(meta: type | None) -> list[TableConstraint]:
    """The CHECK and EXCLUDE constraints ``Meta.constraints`` declares.

    The list may also hold :class:`Unique` declarations; those are keys of the
    table, not conditions, and are read by :func:`_meta_uniques`.
    """
    # dynamic-attr: optional ``constraints`` on the user-defined Meta class
    declared = list(getattr(meta, "constraints", []))
    for item in declared:
        if not isinstance(item, (Check, Exclude, Unique)):
            raise TypeError(
                f"Meta.constraints holds Check(...), Exclude(...) and Unique(...) "
                f"declarations, got {type(item).__name__}: {item!r}"
            )
    return [item for item in declared if not isinstance(item, Unique)]


def _meta_uniques(meta: type | None) -> tuple[Unique, ...]:
    """The :class:`Unique` keys ``Meta.constraints`` declares."""
    # dynamic-attr: optional ``constraints`` on the user-defined Meta class
    declared = getattr(meta, "constraints", [])
    return tuple(item for item in declared if isinstance(item, Unique))


def _shared_table_options(
    name: str, meta: type | None, parent_meta: TableMeta
) -> _TableOptions:
    """The table options of a class that shares its parent's table.

    Everything that describes the table is the parent's — the same list
    objects, so an index or constraint a later descendant registers on the
    table's owner is the table's for every class on it. A table-level option
    this class declares with a different value is refused: a proxy or a
    single-table child cannot rename, re-log or re-route a table its parent
    already owns, and the value used to be silently dropped. ``cache_ttl_seconds`` is
    a per-class query-cache setting and may be overridden.
    """
    inherited: dict[
        str,
        str
        | bool
        | HashPartition
        | AcyclicParent
        | WriteAuthority
        | Storage
        | TableStorage
        | None,
    ] = {
        "comment": parent_meta.comment,
        "table": parent_meta.table,
        "unlogged": parent_meta.unlogged,
        "append_only": parent_meta.append_only,
        "change_token": parent_meta.change_token,
        "hash_partition": parent_meta.hash_partition,
        "database": parent_meta.database,
        "acyclic_parent": parent_meta.acyclic_parent,
        "write_authority": parent_meta.write_authority,
        "file_storage": parent_meta.file_storage,
        "storage": parent_meta.storage,
    }
    for option in _SHARED_TABLE_OPTIONS:
        # dynamic-attr: every table-level option is optional on the user-defined Meta class
        declared = getattr(meta, option, None)
        if option == "acyclic_parent":
            declared = _acyclic_option(declared)
        elif option == "write_authority":
            declared = normalize_write_authority(
                declared, f"Meta.write_authority of {name!r}"
            )
        elif option == "storage":
            declared = _meta_storage(meta)
        elif option == "comment":
            declared = _meta_comment(meta)
        if declared is not None and declared != inherited[option]:
            raise TypeError(
                f"model {name!r} shares table {parent_meta.table!r} with its "
                f"parent and cannot declare Meta.{option} = {declared!r} (the "
                f"table's is {inherited[option]!r})"
            )
    for option, declared_value in (
        ("constraints", [*_meta_constraints(meta), *_meta_uniques(meta)]),
        ("counters", _meta_counters(meta)),
        ("balances", _meta_balances(meta)),
        ("search", _meta_search(meta)),
        ("functions", _meta_functions(meta)),
        ("views", _meta_views(meta)),
        ("triggers", _meta_sql_triggers(meta)),
        (
            "immutable_columns / Meta.mutable_columns",
            declared_column_freeze(meta, f"model {name!r}"),
        ),
        ("balanced_by", _meta_balanced_by(meta)),
    ):
        if declared_value:
            raise TypeError(
                f"model {name!r} shares table {parent_meta.table!r} with its "
                f"parent and cannot declare Meta.{option}; declare them on the "
                f"model that owns the table"
            )
    # dynamic-attr: optional ``cache_ttl_seconds`` on the user-defined Meta class
    cache_ttl_seconds = getattr(meta, "cache_ttl_seconds", None)
    return _TableOptions(
        table=parent_meta.table,
        unlogged=parent_meta.unlogged,
        append_only=parent_meta.append_only,
        change_token=parent_meta.change_token,
        hash_partition=parent_meta.hash_partition,
        database=parent_meta.database,
        acyclic_parent=parent_meta.acyclic_parent,
        write_authority=parent_meta.write_authority,
        column_freeze=parent_meta.column_freeze,
        balanced_by=parent_meta.balanced_by,
        file_storage=parent_meta.file_storage,
        cache_ttl_seconds=parent_meta.cache_ttl_seconds
        if cache_ttl_seconds is None
        else cache_ttl_seconds,
        permission_name=parent_meta.permission_name,
        unique_together=parent_meta.unique_together,
        indexes=parent_meta.indexes,
        constraints=parent_meta.constraints,
        uniques=parent_meta.uniques,
        nulls_not_distinct=parent_meta.nulls_not_distinct,
        counters=parent_meta.counters,
        balances=parent_meta.balances,
        search=parent_meta.search,
        storage=parent_meta.storage,
        comment=parent_meta.comment,
        functions=parent_meta.functions,
        views=parent_meta.views,
        sql_triggers=parent_meta.sql_triggers,
    )


def _own_field_metas(new_class: type) -> dict[str, FieldMeta]:
    """The column metadata of the fields ``new_class``'s own body declares.

    A leading underscore, a ``ClassVar`` (a typed class attribute, shared by
    every instance, never per-row state) and a many-to-many descriptor (a
    junction table, however it was annotated) are not columns.
    """
    own: dict[str, FieldMeta] = {}
    for field_name, annotation in new_class.__annotations__.items():
        if field_name.startswith("_"):
            continue
        if is_classvar_annotation(annotation):
            continue
        field_info = new_class.__dict__.get(field_name)
        if isinstance(field_info, ManyToManyField):
            continue
        db_meta = _get_db_meta(field_info) if isinstance(field_info, FieldInfo) else {}
        own[field_name] = FieldMeta.from_db_meta(field_name, db_meta)
    return own


def _build_table_meta(
    new_class: type,
    *,
    options: _TableOptions,
    fields: dict[str, FieldMeta],
    pk_field: str,
    auto_field: str | None,
    parents: list[type],
    abstract: bool = False,
    proxy: bool = False,
    sti_column: str | None = None,
    sti_type: str | None = None,
) -> TableMeta:
    """The one place a model's ``TableMeta`` is built — for every kind of model.

    The metaclass used to construct ``TableMeta`` by hand in each branch, and
    what one branch computed another did not: a single-table child never got
    ``excluded_fields``, so its ``to_dict()`` returned every
    ``Field(exclude=True)`` column of the root and of itself — a password
    hash's shape of leak — and never got ``vector_columns``, so a VectorField
    it declared was written as an array literal pgvector refuses; nor the
    parent's ``database``, ``cache_ttl_seconds``, ``unique_together`` or ``indexes``.
    Everything derived from the class and its columns is derived here, so a
    field added to ``TableMeta`` is either computed for every kind of model or
    for none.

    A field's declaration is resolved the way attribute lookup does, through
    the MRO rather than the class's own ``__dict__``: an abstract parent
    contributes its FIELDS to a subclass, and a single-table child inherits
    its parent's, so a flag carried by an inherited declaration —
    ``Field(exclude=True)``, a VectorField's dimensions — belongs to the
    subclass too.
    """

    def _declared(fname: str) -> FieldInfo | None:
        # dynamic-attr: metaclass reflection over a user-defined model class
        # that is still being built. The field name is only known at runtime,
        # and the lookup must follow the MRO so a flag declared on an abstract
        # mixin or a single-table parent reaches the subclass.
        declared = getattr(new_class, fname, None)
        return declared if isinstance(declared, FieldInfo) else None

    declarations = {fname: _declared(fname) for fname in fields}
    # Field(exclude=True), for to_dict().
    excluded = frozenset(
        fname
        for fname, fobj in declarations.items()
        if fobj is not None and fobj.exclude
    )
    # VectorField columns, so the write path converts list[float] to pgvector's
    # bracket format without a type lookup per INSERT.
    vector_columns = frozenset(
        fname
        for fname, fobj in declarations.items()
        if fobj is not None and fobj.vector_dimensions is not None
    )
    custom_columns = _custom_field_columns(new_class, fields)
    annotations = declared_annotations(new_class)

    def _is_timestamptz(fname: str) -> bool:
        # The same inputs _field_to_sql_type reads, in its order: an explicit
        # db_type wins, a custom field owns its column, then the annotation.
        decl = declarations[fname]
        if decl is not None and decl.db_type:
            return decl.db_type.strip().upper() in (
                "TIMESTAMPTZ",
                "TIMESTAMP WITH TIME ZONE",
            )
        if fname in custom_columns:
            return False
        return _annotation_pg_key(annotations.get(fname, str)) == "datetime"

    timestamptz_columns = frozenset(f for f in fields if _is_timestamptz(f))
    # FileField/ImageField columns. A row that names a stored file takes it
    # with it when it is deleted, so the table has to say where its files
    # live; a concrete table with such a column and no Meta.file_storage is
    # refused here, by name, rather than leaving every deleted row's file
    # behind with nothing pointing at it.
    file_columns = tuple(
        fname
        for fname, fobj in declarations.items()
        if fobj is not None and fobj.file_field_type is not None
    )
    if file_columns and options.file_storage is None and not abstract:
        raise TypeError(
            f"model {new_class.__name__!r} declares the file column(s) "
            f"{', '.join(file_columns)} and no Meta.file_storage: declare the "
            f"storage its files are saved to (Meta.file_storage = <Storage>) on "
            f"the model that owns table {options.table!r}, so deleting a row "
            f"removes the files it named"
        )
    if not abstract:
        for unique in options.uniques:
            missing = [f for f in unique.fields if f not in fields]
            if missing:
                raise TypeError(
                    f"model {new_class.__name__!r} declares Unique{unique.fields!r}, "
                    f"and {missing} are not columns of {options.table!r}"
                )
            if len(unique.fields) == 1 and fields[unique.fields[0]].unique:
                raise TypeError(
                    f"model {new_class.__name__!r} declares column "
                    f"{unique.fields[0]!r} both Field(unique=True) and "
                    f"Unique({unique.fields!r}); a column set is one UNIQUE "
                    f"constraint — declare it once"
                )
    if options.search is not None:
        missing = [
            f
            for f in (*options.search.fields, *options.search.trigram)
            if f not in fields
        ]
        if missing:
            raise TypeError(
                f"model {new_class.__name__!r} Meta.search names {missing}, which "
                f"are not columns of {options.table!r}"
            )
    if options.storage is not None and options.hash_partition is not None:
        raise TypeError(
            f"model {new_class.__name__!r} declares Meta.storage on a hash-"
            f"partitioned table; PostgreSQL keeps no storage parameters on a "
            f"partitioned table's parent"
        )
    meta = TableMeta(
        table=options.table,
        pk_field=pk_field,
        auto_field=auto_field,
        fields=fields,
        abstract=abstract,
        proxy=proxy,
        unlogged=options.unlogged,
        append_only=options.append_only,
        change_token=options.change_token,
        hash_partition=options.hash_partition,
        parents=parents,
        database=options.database,
        acyclic_parent=options.acyclic_parent,
        write_authority=options.write_authority,
        column_freeze=options.column_freeze,
        balanced_by=options.balanced_by,
        row_scope_column=new_class._row_scope_column,
        cache_ttl_seconds=options.cache_ttl_seconds,
        # Declared, else the class name lowercased — decided once, by the class
        # that owns the table; a proxy or single-table child carries its owner's
        # (its options are the owner's), so rows of one table answer to one name.
        permission_name=options.permission_name or new_class.__name__.lower(),
        sti_column=sti_column,
        sti_type=sti_type,
        unique_together=_scoped_unique_keys(
            options.unique_together,
            new_class._row_scope_column,
            fields,
            pk_field,
            # Only the class that owns a table derives its keys: an abstract
            # class has none, and a proxy or single-table child carries its
            # owner's options (a scope declared on the child alone does not
            # make the shared table scoped).
            abstract or proxy or sti_type is not None,
        ),
        uniques=options.uniques,
        nulls_not_distinct=options.nulls_not_distinct,
        indexes=options.indexes,
        constraints=options.constraints,
        counters=options.counters,
        balances=options.balances,
        search=options.search,
        storage=options.storage,
        comment=options.comment,
        functions=options.functions,
        views=options.views,
        sql_triggers=options.sql_triggers,
        excluded_fields=excluded,
        vector_columns=vector_columns,
        custom_field_columns=custom_columns,
        timestamptz_columns=timestamptz_columns,
        file_storage=options.file_storage,
        file_columns=file_columns,
    )
    # A model class lives for the process (the registry holds it), so its
    # splitter is pinned with it, cells and all.
    meta.key_splitter = pin_closure(model_key_splitter(new_class))
    return meta


def _column_index(declaring_cls: type, field_name: str, field_meta: FieldMeta) -> Index:
    """The index ``Field(index=True)`` / ``unique=True`` asks for, as a ``Meta`` index.

    Named exactly as the owner's own column indexes are (``idx_<table>_<col>``,
    ``uq_<table>_<col>``); a vector column gets its access method, operator
    class and parameters, as the owner's own vector columns do.
    """
    if field_meta.unique:
        return Index(fields=(field_name,), unique=True)
    declaration = _declared_column(declaring_cls, field_name)
    if isinstance(declaration, FieldInfo) and declaration.vector_dimensions is not None:
        return Index(
            fields=(field_name,),
            using=declaration.vector_index_type or "hnsw",
            opclasses=(declaration.vector_index_ops or "vector_cosine_ops",),
            params=declaration.vector_index_params,
        )
    return Index(fields=(field_name,))


def _sti_child_indexes(
    owner: type,
    child: type,
    own_fields: dict[str, FieldMeta],
    declared: list[Index],
) -> list[Index]:
    """The indexes a single-table child adds to the shared table, checked, not yet recorded.

    A child's indexes are the table's, and the table is created from its owner,
    so they are recorded on the owner's ``Meta.indexes`` — the list the CREATE
    TABLE and ``makemigrations`` both read. That covers what the child's
    abstract mixins declare, what its own ``Meta.indexes`` says, and the
    ``index=True`` / ``unique=True`` of its own columns; all three used to be
    dropped, so the table was created without them and nothing noticed.

    An index already on the table under the same name and with the same
    definition is the same index (two branches sharing a mixin); the same name
    with a different definition is refused, because ``CREATE INDEX IF NOT
    EXISTS`` would keep whichever came first without a word.
    """
    table = owner._meta.table
    owner_fields = owner._meta.fields
    wanted = list(declared)
    for field_name, field_meta in own_fields.items():
        if field_name in owner_fields or field_meta.primary_key:
            continue
        if field_meta.index or field_meta.unique:
            wanted.append(_column_index(child, field_name, field_meta))
    by_name = {_index_ddl_name(table, idx): idx for idx in owner._meta.indexes}
    added: list[Index] = []
    for idx in wanted:
        name = _index_ddl_name(table, idx)
        existing = by_name.get(name)
        if existing is None:
            by_name[name] = idx
            added.append(idx)
        elif existing != idx:
            raise TypeError(
                f"single-table model {child.__qualname__} declares index "
                f"{name!r} on table {table!r} as {idx!r}, and the table already "
                f"has it as {existing!r}; rename one"
            )
    return added


def _finish_model_class(
    new_class: type, registry_key: str, namespace: dict[str, object]
) -> None:
    """What every table-backed model does once its metadata and manager exist.

    Registered for foreign-key resolution; a forward reference to it by class
    name — ``Field(foreign_key="Memo")`` declared before ``Memo`` — resolved to
    its table; its many-to-many descriptors configured; its foreign keys
    handed to the query cache for invalidation; its hydration fast path
    decided; and the class pinned. One sequence for concrete, proxy and
    single-table models, so none of them skips a step.
    """
    table_name = new_class._meta.table
    # Decided before the class is registered: it refuses a column no row can
    # be read back from, and a refused class must not be left in the registry
    # for a later foreign key, fixture or migration to find.
    _setup_from_record_fast_path(new_class)
    _resolve_column_freeze(new_class)
    balance = new_class._meta.balanced_by
    if balance is not None:
        columns = (*new_class._meta.fields, *new_class._meta.sti_child_fields)
        validate_journal_balance(
            balance,
            columns,
            _indexed_leading_columns(new_class._meta),
            f"model {new_class.__name__!r}",
            nullable=_nullable_columns(new_class),
            amount_type=(
                _field_to_sql_type(new_class, balance.amount)
                if balance.amount in columns
                else ""
            ),
        )
    _register_model(registry_key, new_class)

    # Resolve any forward-reference FKs that may now be resolvable.
    for _reg_cls in _model_registry.values():
        if not _reg_cls._meta.fields:
            continue
        for _fmeta in _reg_cls._meta.fields.values():
            fk = _fmeta.foreign_key
            if (
                isinstance(fk, str)
                and fk
                and fk[0].isupper()
                and "_" not in fk
                and "." not in fk
            ):
                if new_class.__name__ == fk:
                    _fmeta.foreign_key = table_name

    for attr_name in list(namespace.keys()):
        attr = namespace.get(attr_name)
        if isinstance(attr, ManyToManyField):
            attr._configure(new_class, attr_name)

    # Register FK dependencies for query cache invalidation
    with contextlib.suppress(Exception):
        get_query_cache().register_model(new_class)

    # A table with one writer gets the queryset class that writer uses, built
    # now from the manager's own class so every mixin filter still applies.
    authority = new_class._meta.write_authority
    if authority is not None:
        validate_owned_columns(
            authority,
            {name: fmeta.editable for name, fmeta in new_class._meta.fields.items()},
            f"{new_class.__name__}.Meta.write_authority",
        )
        new_class._meta.authority_queryset_class = authority_queryset_class(
            type(new_class.objects)
        )
    _pin_model_class(new_class)


def _resolve_column_freeze(model: type) -> None:
    """Resolve the table's fixed columns against its columns, once.

    The Meta's declaration merged with what the model's mixins derive (a
    frozen interval ledger), the columns every write moves (the ORM's stamp,
    a change token) made writable, every name checked. Idempotent: a proxy or
    single-table child starts from its owner's resolved freeze and arrives at
    the same one.
    """
    meta = model._meta
    managed = frozenset(model._stamp_set_based_update(()))
    if meta.change_token is not None:
        managed = managed | {meta.change_token}
    meta.column_freeze = resolve_column_freeze(
        meta.column_freeze,
        model._derived_column_freeze(),
        columns=(*meta.fields, *meta.sti_child_fields),
        managed=managed,
        append_only=meta.append_only,
        where=f"model {model.__name__!r}",
    )


class ModelMeta(type(_BaseModel)):
    """Metaclass that sets up database metadata and the QuerySet manager.

    Supports four inheritance patterns:
    - Abstract models (Meta.abstract = True): share fields without creating a table
    - Proxy models (Meta.proxy = True): same table, different Python class
    - Single-table children (Meta.sti = True): the parent's table, a discriminator
    - Concrete inheritance: each model gets its own table with its own fields

    Every one of them gets its ``TableMeta`` from :func:`_build_table_meta` and,
    when it has a table, finishes through :func:`_finish_model_class`.
    """

    def __new__(mcs, name, bases, namespace, **kwargs):
        new_class = super().__new__(mcs, name, bases, namespace, **kwargs)

        # Skip the base Model class
        if name == "Model" and not any(hasattr(b, "_meta") for b in bases):
            return new_class
        _resolve_enum_coercers(new_class)

        # Extract Meta — a user-defined inner class whose every option is optional.
        # dynamic-attr: reflecting over an arbitrary user model's optional inner ``Meta`` class
        meta = namespace.get("Meta") or getattr(new_class, "Meta", None)
        # dynamic-attr: ``abstract`` is an optional flag on the user-defined Meta class
        is_abstract = getattr(meta, "abstract", False)
        # dynamic-attr: ``proxy`` is an optional flag on the user-defined Meta class
        is_proxy = getattr(meta, "proxy", False)
        # dynamic-attr: ``sti`` is an optional flag on the user-defined Meta class
        is_sti = getattr(meta, "sti", False)

        # Abstract models: build field metadata but skip table/QuerySet/registration
        # Fields are inherited by concrete subclasses
        if is_abstract:
            abstract_fields = {}
            abstract_pk = None
            abstract_auto = None
            abstract_indexes: list[Index] = []
            abstract_constraints: list[TableConstraint] = []
            abstract_uniques: list[Unique] = []

            # Inherit from parent abstract models first
            for base in bases:
                if hasattr(base, "_meta") and base._meta.abstract:
                    abstract_fields.update(base._meta.fields)
                    abstract_indexes.extend(base._meta.indexes)
                    abstract_constraints.extend(base._meta.constraints)
                    abstract_uniques.extend(base._meta.uniques)
                    if base._meta.pk_field and base._meta.pk_field in base._meta.fields:
                        abstract_pk = base._meta.pk_field
                    if base._meta.auto_field:
                        abstract_auto = base._meta.auto_field

            # Add this abstract model's own fields
            for field_name, meta_entry in _own_field_metas(new_class).items():
                abstract_fields[field_name] = meta_entry
                if meta_entry.primary_key:
                    abstract_pk = field_name
                if meta_entry.auto:
                    abstract_auto = field_name

            # An abstract model carries its own Meta.indexes forward so a
            # concrete subclass inherits them along with the fields they index.
            # dynamic-attr: optional ``indexes`` on the user-defined Meta class
            abstract_indexes.extend(getattr(meta, "indexes", []))
            abstract_constraints.extend(_meta_constraints(meta))
            abstract_uniques.extend(_meta_uniques(meta))
            if (
                _meta_counters(meta)
                or _meta_balances(meta)
                or _meta_search(meta) is not None
            ):
                raise TypeError(
                    f"abstract model {name!r} cannot declare Meta.counters, "
                    f"Meta.balances or Meta.search: their triggers and a search "
                    f"index belong to a table; declare them on the concrete model"
                )

            new_class._meta = _build_table_meta(
                new_class,
                options=_TableOptions(
                    table="",
                    indexes=abstract_indexes,
                    constraints=abstract_constraints,
                    uniques=tuple(abstract_uniques),
                ),
                fields=abstract_fields,
                pk_field=abstract_pk or "id",
                auto_field=abstract_auto,
                parents=[],
                abstract=True,
            )
            return new_class

        # Find parent models with _meta (for inheritance)
        parent_models = []
        parent_fields = {}
        parent_indexes: list[Index] = []
        parent_constraints: list[TableConstraint] = []
        parent_uniques: list[Unique] = []
        for base in bases:
            if hasattr(base, "_meta"):
                parent_models.append(base)
                # Abstract parents contribute their fields AND their indexes to
                # the concrete subclass. Without the indexes a mixin that owns
                # an invariant (a partial UNIQUE, a compound lookup) cannot
                # express it in Meta at all, because the concrete class declares
                # its own Meta and the table name the index needs lives there.
                # The alternative every such mixin reaches for is hand-written
                # CREATE INDEX run from a startup hook, which `hyper setup`
                # never sees.
                if base._meta.abstract:
                    parent_fields.update(base._meta.fields)
                    parent_indexes.extend(base._meta.indexes)
                    parent_constraints.extend(base._meta.constraints)
                    parent_uniques.extend(base._meta.uniques)

        # Proxy models: reuse parent table, inherit all parent fields
        if is_proxy:
            parent = None
            for base in bases:
                if (
                    hasattr(base, "_meta")
                    and not base._meta.abstract
                    and base._meta.table
                ):
                    parent = base
                    break
            if parent is None:
                raise TypeError(
                    f"Proxy model '{name}' must inherit from a concrete Model"
                )

            new_class._meta = _build_table_meta(
                new_class,
                options=_shared_table_options(name, meta, parent._meta),
                fields=dict(parent._meta.fields),
                pk_field=parent._meta.pk_field,
                auto_field=parent._meta.auto_field,
                parents=[parent],
                proxy=True,
            )
            new_class.objects = QuerySet(new_class)
            # Register proxy under the same table name
            _finish_model_class(
                new_class, parent._meta.table + "__proxy__" + name.lower(), namespace
            )
            return new_class

        # Single-Table Inheritance (STI): child shares parent's table
        # with a discriminator column to distinguish row types.
        if is_sti:
            parent = None
            for base in bases:
                if (
                    hasattr(base, "_meta")
                    and not base._meta.abstract
                    and not base._meta.proxy
                ):
                    parent = base
                    break
            if parent is None:
                raise TypeError(
                    f"STI model '{name}' must inherit from a concrete Model"
                )

            # dynamic-attr: ``sti_column`` is an optional override on the user-defined Meta class
            sti_column = getattr(meta, "sti_column", "type")
            # dynamic-attr: ``sti_type`` is an optional override on the user-defined Meta class
            sti_type = getattr(meta, "sti_type", name.lower())

            # Inherit parent fields + add child's own fields
            child_fields = dict(parent._meta.fields)

            # Ensure discriminator column exists in fields
            if sti_column not in child_fields:
                child_fields[sti_column] = FieldMeta(
                    name=sti_column,
                    index=True,
                )

            # This child's own fields (nullable columns on the shared table):
            # first every column an abstract base listed beside the parent
            # contributes — ``class Memo(ExtraMixin, TimestampMixin, Doc)`` —
            # exactly as the concrete branch below takes them, then the
            # child's own annotations. A class's ``__annotations__`` holds only
            # what its own body declared, so reading that alone dropped every
            # mixin column: the table was created without them, and save()
            # wrote the mixin's attributes nowhere.
            own_fields: dict[str, FieldMeta] = dict(parent_fields)
            own_fields.update(_own_field_metas(new_class))
            child_fields.update(own_fields)

            # The child's metadata comes first, from the same builder as every
            # other model's, and before any check that asks a column's type:
            # a column's type can be a custom field's ``db_type()``, read off
            # ``custom_field_columns``, and until the child has its own
            # metadata that lookup lands on the PARENT's and answers from the
            # annotation instead.
            new_class._meta = _build_table_meta(
                new_class,
                options=_shared_table_options(name, meta, parent._meta),
                fields=child_fields,
                pk_field=parent._meta.pk_field,
                auto_field=parent._meta.auto_field,
                parents=[parent],
                sti_column=sti_column,
                sti_type=sti_type,
            )

            # Every descendant's own columns and indexes belong to the table's
            # OWNER, the class whose DDL creates the shared table — however
            # deep the chain. Refused before anything shared is mutated when a
            # column name is already on the table as a different type, a
            # discriminator is taken, or an index name is already the table's
            # with another definition.
            sti_owner = _sti_table_owner(parent)
            _refuse_conflicting_sti_columns(sti_owner, new_class, own_fields)
            _refuse_duplicate_sti_type(sti_owner, new_class, sti_type)
            # dynamic-attr: optional ``indexes`` on the user-defined Meta class
            child_declared_indexes = parent_indexes + list(getattr(meta, "indexes", []))
            new_indexes = _sti_child_indexes(
                sti_owner, new_class, own_fields, child_declared_indexes
            )

            # Also set STI info on the parent if not already set
            if parent._meta.sti_column is None:
                parent._meta.sti_column = sti_column
                parent._meta.sti_type = _owner_sti_type(parent)
                # Add discriminator to parent fields if missing
                if sti_column not in parent._meta.fields:
                    parent._meta.fields[sti_column] = FieldMeta(
                        name=sti_column,
                        index=True,
                    )
                    # fields dict just changed — drop the parent's memoized
                    # column tuples so column_names/writable_columns rebuild.
                    parent._meta.invalidate_column_cache()

            # Track child fields on the table's owner for DDL generation (hyper
            # setup creates all columns on the shared table, from the owner).
            # Stored as (declaring_class, FieldMeta) so the DDL and the
            # migration extractor resolve the type from the class that
            # declared the column.
            _register_sti_child_columns(sti_owner, new_class, own_fields)
            _register_sti_type(sti_owner, new_class)
            # The owner's index list was pinned with the owner; what lands on
            # it later is pinned as it lands.
            for idx in new_indexes:
                immortal(idx)
                sti_owner._meta.indexes.append(idx)

            # A queryset class of this child's own, which auto-adds
            # WHERE type = 'child_type' to everything it compiles ON TOP OF
            # every filter the parent's queryset applies and every mixin the
            # child lists itself — soft-delete, versioning, tenant scope, an
            # application's own mixin. The discriminator is compiled into the
            # class dict rather than closed over by the methods: a closure
            # cell is one shared object per read and these methods run per
            # query. See :class:`STIQuerySet` and :func:`_sti_queryset_bases`.
            sti_queryset_class = type(
                name + "STIQuerySet",
                _sti_queryset_bases(parent, bases),
                {
                    "_sti_column": sti_column,
                    "_sti_type": sti_type,
                    "_sti_where_template": f"{qi(sti_column)} = {{}}",
                    "_sti_mixin_key": ("sti", sti_column, sti_type),
                },
            )
            new_class.objects = sti_queryset_class(new_class)
            _finish_model_class(
                new_class, parent._meta.table + "__sti__" + name.lower(), namespace
            )
            return new_class

        # Concrete model — build field metadata from annotations
        # dynamic-attr: optional ``table`` override on the user-defined Meta class
        table_name = getattr(meta, "table", None) or name.lower() + "s"

        fields_meta = {}
        pk_field = None
        auto_field = None

        # Start with inherited abstract parent fields
        fields_meta.update(parent_fields)
        if parent_fields:
            for f in parent_fields.values():
                if f.primary_key:
                    pk_field = f.name
                if f.auto:
                    auto_field = f.name

        # Add this class's own fields
        for field_name, meta_entry in _own_field_metas(new_class).items():
            fields_meta[field_name] = meta_entry
            if meta_entry.primary_key:
                pk_field = field_name
            if meta_entry.auto:
                auto_field = field_name

        # Default primary key
        if pk_field is None:
            pk_field = "id"

        new_class._meta = _build_table_meta(
            new_class,
            options=_declared_table_options(
                meta,
                table_name,
                parent_indexes,
                parent_constraints,
                tuple(parent_uniques),
            ),
            fields=fields_meta,
            pk_field=pk_field,
            auto_field=auto_field,
            parents=parent_models,
        )
        # A declared CHECK that names a column the table does not have, or a
        # value with no exact SQL literal, fails here — at import — rather than
        # at the first ``hyper setup``.
        _compile_declared_checks(new_class)
        # Likewise a Meta.acyclic_parent that names no parent column or no key.
        acyclic_guard(new_class)
        # And a Meta.counters entry whose key, column or condition is not there.
        register_counters(new_class)
        # And a Meta.balances entry whose journal, key or balance model is wrong.
        register_balances(new_class, _field_to_sql_type)
        # And a Meta.retention whose column, condition or authority is wrong.
        register_retention(new_class, meta)

        # Attach QuerySet manager — collect ALL custom QuerySet classes from bases
        # and compose them via dynamic multiple inheritance. This ensures mixins
        # like TenantMixin + SoftDeleteMixin both get their _build_where_tree()
        # called via MRO chain (each calls super()._build_where_tree()).
        qs_classes: list[type] = []
        for base in bases:
            # dynamic-attr: probing an arbitrary base class for the optional framework ``_queryset_class`` marker (defined or inherited on mixins like TenantMixin/SoftDeleteMixin)
            qs_cls = getattr(base, "_queryset_class", None)
            if (
                qs_cls is not None
                and qs_cls is not QuerySet
                and qs_cls not in qs_classes
            ):
                qs_classes.append(qs_cls)

        if len(qs_classes) == 0:
            queryset_class = QuerySet
        elif len(qs_classes) == 1:
            queryset_class = qs_classes[0]
        else:
            # Compose: create a class inheriting from all custom QuerySets.
            # MRO order matches mixin declaration order, so _build_where_tree()
            # chains correctly: TenantQS -> SoftDeleteQS -> VersionedQS -> QuerySet
            composed_name = "_".join(c.__name__ for c in qs_classes)
            queryset_class = type(composed_name, tuple(qs_classes), {})

        new_class.objects = queryset_class(new_class)
        _finish_model_class(new_class, table_name, namespace)
        return new_class


@dataclass(frozen=True, slots=True)
class Index:
    """Declarative index definition for Model Meta.indexes.

    Usage in Model Meta::

        class Meta:
            table = "my_table"
            indexes = [
                Index(fields=("tenant_id", "state_id"), where="is_deleted = FALSE"),
                Index(fields=("tenant_id", "-created_at")),  # DESC
                Index(fields=("tenant_id", "ticket_number"), unique=True),
                Index(fields=("title",), using="gin", opclasses=("gin_trgm_ops",)),
                Index(expressions=("lower(email)",), unique=True, name="uq_my_table_email"),
            ]

    A full-text index is not written here: ``Meta.search = SearchSpec(...)``
    declares the document, and its GIN index and ``QuerySet.search()`` are
    rendered from that one declaration, so the query can always use the index.
    """

    fields: tuple[str, ...] = ()
    name: str | None = None
    unique: bool = False
    using: str = "btree"
    where: str | None = None
    opclasses: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    params: dict[str, int | str] | None = None
    expressions: tuple[str, ...] = ()


def _index_ddl_name(table: str, idx: Index) -> str:
    """Return the index name ``_generate_index_ddl`` would emit for ``idx``.

    An explicit ``Index(name=...)`` wins; otherwise a deterministic
    ``{idx|uq}_{table}_{cols}`` slug (truncated to Postgres' 63-char limit) is
    derived. Exposed so the migration differ can match a declared Meta index
    against an already-created live index by name and stay idempotent, without
    re-implementing the naming rule.
    """
    if idx.name:
        return idx.name
    prefix = "uq" if idx.unique else "idx"
    col_slug = "_".join(f.lstrip("-") for f in idx.fields) if idx.fields else "expr"
    name = f"{prefix}_{table}_{col_slug}"
    return name[:63] if len(name) > 63 else name


def _generate_index_ddl(table: str, idx: Index) -> str:
    """Generate CREATE INDEX DDL from an Index definition.

    All identifiers (table name, column names) are validated by
    :func:`hyperdjango.sqlident.validate_identifier` -- with its 63-byte
    bound: PostgreSQL silently truncates a longer index column name, and this
    refuses it by name. Expression indexes bypass column validation since they
    contain raw SQL (e.g., to_tsvector calls).
    """
    validate_identifier(table, kind="table", source="index DDL")

    # Build column list
    if idx.expressions:
        col_parts = list(idx.expressions)
    else:
        col_parts = []
        for i, f in enumerate(idx.fields):
            desc = f.startswith("-")
            col_name = f.lstrip("-")
            validate_identifier(col_name, kind="column", source="index DDL")
            part = qi(col_name)
            if i < len(idx.opclasses) and idx.opclasses[i]:
                part += f" {idx.opclasses[i]}"
            if desc:
                part += " DESC"
            col_parts.append(part)

    # Auto-generate name if not provided (single source of truth for the rule).
    name = _index_ddl_name(table, idx)

    # Build SQL
    unique = "UNIQUE " if idx.unique else ""
    using = f" USING {idx.using}" if idx.using != "btree" else ""
    cols = ", ".join(col_parts)
    sql = f"CREATE {unique}INDEX IF NOT EXISTS {name} ON {qi(table)}{using} ({cols})"

    # INCLUDE columns
    if idx.include:
        include_cols = ", ".join(qi(c) for c in idx.include)
        sql += f" INCLUDE ({include_cols})"

    # WITH parameters
    if idx.params:
        with_parts = ", ".join(f"{k} = {v}" for k, v in idx.params.items())
        sql += f" WITH ({with_parts})"

    # WHERE clause
    if idx.where:
        sql += f" WHERE {idx.where}"

    return sql


@dataclass(slots=True)
class FieldMeta:
    """Database metadata for a model field."""

    name: str
    primary_key: bool = False
    auto: bool = False
    unique: bool = False
    index: bool = False
    editable: bool = (
        True  # False → never writable via ModelSerializer (mass-assignment guard)
    )
    foreign_key: str | None = None
    related_name: str | None = None
    one_to_one: bool = False
    on_delete: str | None = None  # CASCADE, SET NULL, RESTRICT, etc.
    has_db_default: bool = False  # column has a DB-side DEFAULT (db_default=)
    comment: str | None = None  # Field(description=...): COMMENT ON COLUMN
    # Field(renamed_from=...): the column's name in an earlier release.
    renamed_from: str | None = None

    @classmethod
    def from_db_meta(cls, name: str, db_meta: dict) -> FieldMeta:
        """Build a FieldMeta from a ``_get_db_meta()`` dict — the SINGLE
        construction point.

        ``_get_db_meta`` produces exactly this dataclass's fields (minus ``name``),
        so a new field attribute is added in ONE place (``_get_db_meta`` + the
        dataclass) and flows to every model path automatically, instead of being
        hand-threaded through each ``FieldMeta(...)`` call site (which silently
        drifts — a missed site is how ``editable`` regressed). An empty dict
        (non-FieldInfo entries) yields all defaults.
        """
        return cls(name=name, **db_meta)


@dataclass(slots=True)
class TableMeta:
    """Database metadata for a model."""

    table: str
    pk_field: str  # First/only PK field (single-PK fast path)
    auto_field: str | None
    fields: dict[str, FieldMeta]
    abstract: bool = False
    proxy: bool = False
    unlogged: bool = False  # CREATE UNLOGGED TABLE (no WAL, fast, lost on crash)
    append_only: bool = False  # DB-enforced append-only: a BEFORE UPDATE/DELETE trigger
    # RAISEs, so audit/consent/outcome rows are immutable even to a stray ORM .update()/
    # .delete() or a hand SQL session (forensic integrity by construction, not convention)
    change_token: str | None = (
        None  # DB-owned opaque token refreshed on every INSERT/UPDATE
    )
    hash_partition: HashPartition | None = None
    parents: list[type] = field(default_factory=list)
    database: str | None = None  # Named database for multi-db routing
    # Meta.acyclic_parent — the column naming a row's parent in this table; the
    # table then refuses a parent cycle (see ``hyperdjango.hierarchy``).
    acyclic_parent: AcyclicParent | None = None
    # Meta.write_authority — the one service (or few) that writes this table,
    # and the queryset class it writes through; the generic writers refuse it
    # (see ``hyperdjango.write_authority``).
    write_authority: WriteAuthority | None = None
    # Meta.immutable_columns / Meta.mutable_columns (or a frozen interval
    # ledger) — the columns fixed once a row is inserted, held by a trigger
    # and refused by the ORM before it writes (see
    # ``hyperdjango.immutable_columns``). As declared on the table options,
    # then resolved against the columns in ``_finish_model_class``.
    column_freeze: ColumnFreeze | None = None
    # Meta.balanced_by — the journal groups whose debits must equal their
    # credits at COMMIT, held by a deferred constraint trigger (see
    # ``hyperdjango.journal``).
    balanced_by: JournalBalance | None = None
    # The column that scopes this table's rows (``TenantMixin``'s
    # ``tenant_id``), from the model's ``_row_scope_column``. Every instance
    # write carries it in its WHERE, no UPDATE sets it, and inserts are
    # stamped through ``Model._scope_insert`` (see ``row_where_clause``).
    row_scope_column: str | None = None
    # Built from the model's own manager class once the manager exists
    # (``_finish_model_class``), never by the constructor.
    authority_queryset_class: type | None = field(default=None, init=False)
    cache_ttl_seconds: int | None = None  # Default query cache TTL in seconds
    # The name the model's default permissions are scoped by: ``Meta.permission_name``,
    # else the table owner's class name lowercased (None only on an abstract
    # model, which has no rows); ``auth.permissions.model_perm_name`` reads it.
    permission_name: str | None = None
    sti_column: str | None = None  # Discriminator column name (STI)
    sti_type: str | None = None  # Discriminator value for this model (STI)
    # On the model that owns a single-table hierarchy's table: every
    # descendant's own columns, at any depth, in declaration order, each with
    # the class that declared it. Empty on every other model.
    sti_child_fields: dict[str, tuple[type, FieldMeta]] = field(default_factory=dict)
    # On the model that owns a single-table hierarchy's table: the class every
    # discriminator value names, the owner's own included, so a row read or
    # loaded without a class (a fixture record names only its table) can be
    # given the one whose columns it has. Empty on every other model.
    sti_types: dict[str, type] = field(default_factory=dict)
    unique_together: list[tuple[str, ...]] = field(
        default_factory=list
    )  # Composite UNIQUE constraints: Meta.unique_together, then each Unique
    # in Meta.constraints — the one list every reader of the table's keys walks.
    # The Unique declarations themselves, own and inherited from abstract
    # parents, so a concrete subclass of an abstract model keeps its keys.
    uniques: tuple[Unique, ...] = ()
    # The unique_together keys declared Unique(..., nulls_distinct=False):
    # UNIQUE NULLS NOT DISTINCT, where a NULL in the key collides with a NULL.
    nulls_not_distinct: frozenset[tuple[str, ...]] = frozenset()
    excluded_fields: frozenset[str] = field(
        default_factory=frozenset
    )  # Fields with Field(exclude=True), pre-computed at class creation
    indexes: list[Index] = field(default_factory=list)  # Meta.indexes definitions
    # Meta.constraints — declared CHECK and EXCLUDE constraints on this table.
    # The CHECKs derived from enum-annotated or bounded columns, and the
    # exclusions a model's mixins derive, are not listed here; they are
    # computed with these by ``model_check_constraints``.
    constraints: list[TableConstraint] = field(default_factory=list)
    # Meta.counters — the parent columns this table's rows are counted into,
    # kept by a trigger ``hyper setup`` installs (see ``hyperdjango.counters``).
    counters: tuple[CounterCache, ...] = ()
    # Meta.balances — the running balances this journal's lines are summed
    # into, kept by triggers ``hyper setup`` installs (``hyperdjango.balances``).
    balances: tuple[BalanceCache, ...] = ()
    # Meta.search — the full-text document ``QuerySet.search()`` matches; its
    # GIN index is among ``indexes``, rendered from the same vector.
    search: SearchSpec | None = None
    # Meta.storage — the table's storage parameters (fillfactor, autovacuum),
    # in its CREATE TABLE and brought to by the repair (``hyperdjango.table_storage``).
    storage: TableStorage | None = None
    # Meta.comment — the table's COMMENT ON TABLE (``hyperdjango.table_comments``).
    comment: str | None = None
    # Meta.functions / Meta.views — the SQL functions and views this model's
    # table owns, created after every table (``hyperdjango.schema_objects``).
    functions: tuple[SqlFunction, ...] = ()
    views: tuple[SqlView, ...] = ()
    # Meta.triggers — the application triggers on this table; None when the
    # model declares none and so manages none (``hyperdjango.schema_objects``).
    sql_triggers: tuple[SqlTrigger, ...] | None = None
    vector_columns: frozenset[str] = field(
        default_factory=frozenset
    )  # VectorField columns — Model._insert/_update must serialize
    # list[float] values as pgvector bracket-format strings
    # (`[0.1,0.2,...]`), NOT as PG array literals (`{0.1,0.2,...}`)
    # which is what pg.zig's generic list-handling path produces.

    # Columns declared with create_field(SomeCustomField()), each mapped to the
    # field instance that owns the translation between the Python value an
    # attribute holds and the value the column stores. Resolved once at class
    # creation so the write and hydration paths cost one dict lookup per column
    # rather than a per-row FieldInfo walk, and empty for the overwhelming
    # majority of models, which lets both paths gate on a single truth test.
    custom_field_columns: dict[str, CustomField] = field(default_factory=dict)
    # Columns typed TIMESTAMPTZ (a datetime annotation, or an explicit
    # timestamptz db_type): every write path refuses a naive datetime for them.
    timestamptz_columns: frozenset[str] = field(default_factory=frozenset)
    # Meta.file_storage — where the files this table's FileField/ImageField
    # columns name are stored; a table option a proxy or single-table child
    # takes from its owner. Required when the table has such a column: a
    # delete of a row removes the files it named, and only through this.
    file_storage: Storage | None = None
    # The FileField/ImageField columns, in declaration order: what a DELETE
    # returns so the files its rows named are removed after COMMIT. Empty for
    # nearly every model, so both delete paths gate on one truth test.
    file_columns: tuple[str, ...] = ()

    # Memoized immutable column tuples — the hot row-hydration paths
    # (select_related, annotations, from_record) touch these once per row
    # × per related model, so a per-access ``list(fields.keys())`` rebuild
    # is measurable overhead. Computed lazily on first access and cached;
    # ``invalidate_column_cache()`` clears them when ``fields`` mutates
    # (STI discriminator injection). init=False so they stay out of the
    # generated ``__init__`` signature.
    _column_names_cache: tuple[str, ...] | None = field(default=None, init=False)
    _writable_columns_cache: tuple[str, ...] | None = field(default=None, init=False)
    _assignable_columns_cache: tuple[str, ...] | None = field(default=None, init=False)

    # How a filter key over this model is read (``query.model_key_splitter``),
    # built once where the class is made and pinned with the rest of the meta.
    # Every WHERE and HAVING tree a query compiles hands it to the resolvers;
    # built per query, each one stored a new reference to the same shared
    # module function, and the base WHERE tree ran at 0.25x across
    # twenty-four threads.
    key_splitter: KeySplitter | None = field(default=None, init=False)

    # Memoized write-SQL templates. save()/delete() otherwise rebuild the
    # INSERT/UPDATE/DELETE string (", ".join + f-strings) on every call, unlike
    # QuerySet._build_* which compile once. Each cache is keyed by an immutable
    # tuple that changes whenever the model's columns change (INSERT by the
    # actual per-call column subset, UPDATE by writable_columns), so a column
    # mutation (STI discriminator injection) naturally lands on a fresh key —
    # no stale template is ever served and no explicit invalidation is needed.
    # DELETE depends only on the (fixed) table + PK, so it caches one string.
    # Single dict.get / dict[key]= ops are atomic on this free-threaded build;
    # the memo is idempotent (same key → byte-identical SQL) so a concurrent
    # miss at worst recomputes an identical value — never corrupts.
    _insert_sql_cache: dict[tuple[str, ...], tuple[str, str | None]] = field(
        default_factory=dict, init=False
    )
    #: What each filter key that is not a plain column of this model means, as
    #: ``filter()`` resolved it: "" when it compiles as written, or the first
    #: hop of a path across a reverse relation. Filled, bounded and cleared by
    #: ``hyperdjango.query`` (see ``_classify_condition_key``); pinned with the
    #: meta, and every key and answer is pinned as it is stored, because
    #: ``filter()`` reads it on every call that names such a key.
    condition_keys: BoundedMap[str, str] = field(
        default_factory=new_condition_keys, init=False
    )
    #: The ``get_or_create``/``update_or_create`` lookup-name sets (sorted,
    #: comma-joined) a unique key of this table covers, as
    #: ``hyperdjango.query`` found them. Only covered sets are stored — every
    #: name in one is a column of this model, so the table is bounded by the
    #: column sets program text names — and each key is pinned as it is stored.
    race_safe_lookups: dict[str, bool] = field(default_factory=dict, init=False)
    _update_sql_cache: dict[tuple[str, ...], tuple[tuple[str, ...], str]] = field(
        default_factory=dict, init=False
    )
    #: Entries pinned across both write-SQL tables so far, for this model. Only
    #: ever rises — nothing un-pins — which is what makes ``_WRITE_SQL_PIN_MAX``
    #: a statement about the process rather than about one table generation.
    #: Written and read under ``_write_sql_lock``, which the hit path never
    #: takes.
    _write_sql_pinned: int = field(default=0, init=False)
    _delete_sql_cache: str | None = field(default=None, init=False)

    # This metadata's identity, already spelled as text, for the compiled-SQL
    # cache key. That cache is one dictionary every request thread reads, and a
    # dictionary whose keys are all strings is looked up by a specialised path
    # that compares by hash and identity; a key holding anything else compares
    # element by element and reference-counts what it compares, which is a
    # write to memory every thread shares. Keeping the key a string is
    # therefore the difference between the cache read scaling with threads and
    # not, and the model half of that string is decided here — once, while the
    # class statement runs — rather than formatted on every query.
    #
    # The address is what makes it unique: two models may share a table (a
    # proxy, an inheritance child) and still compile different SQL, and each
    # has its own metadata object. The object is held by its model class, which
    # the model registry holds for the life of the process, so the address is
    # never reused while a key built from it is still in the cache.
    cache_key_prefix: str = field(default="", init=False)

    def __post_init__(self) -> None:
        # int-format: once per model class, when its metadata is built
        self.cache_key_prefix = f"{self.table}#{id(self):x}#"

    @property
    def pk_fields(self) -> list[str]:
        """All primary key fields. For composite PKs, returns multiple entries."""
        pks = [name for name, f in self.fields.items() if f.primary_key]
        return pks or [self.pk_field]

    @property
    def is_composite_pk(self) -> bool:
        """True if this model has a composite (multi-field) primary key."""
        return len(self.pk_fields) > 1

    @property
    def column_names(self) -> tuple[str, ...]:
        """All column names, in field-definition order (immutable, cached).

        The memo is pinned as it is stored rather than by the metaclass, because
        ``invalidate_column_cache()`` can drop it after the class statement has
        finished (STI injects a discriminator into a parent that was already
        built) and the tuple computed afterwards has to be pinned too. Every
        row-hydration and write path reads this tuple, so an unpinned one is a
        contended reference count per row.
        """
        cache = self._column_names_cache
        if cache is None:
            cache = immortal(tuple(self.fields.keys()))
            self._column_names_cache = cache
        return cache

    @property
    def writable_columns(self) -> tuple[str, ...]:
        """Non-auto (INSERT/UPDATE-able) column names (immutable, cached).

        Pinned where it is memoized, for the reason given on
        :attr:`column_names`.
        """
        cache = self._writable_columns_cache
        if cache is None:
            cache = immortal(
                tuple(name for name, f in self.fields.items() if not f.auto)
            )
            self._writable_columns_cache = cache
        return cache

    @property
    def assignable_columns(self) -> tuple[str, ...]:
        """The columns a generic form may assign from a request: writable and
        not ``Field(editable=False)``.

        One rule for every generic writer that takes a caller's field names —
        a class-based view's default field list, a ``ModelForm`` with
        ``fields = "__all__"``, the admin's form — the same rule
        ``ModelSerializer`` applies. A privilege flag, an ownership stamp or a
        state a service moves is never mass-assigned by one of them.
        """
        cache = self._assignable_columns_cache
        if cache is None:
            cache = immortal(
                tuple(
                    name for name, f in self.fields.items() if not f.auto and f.editable
                )
            )
            self._assignable_columns_cache = cache
        return cache

    def invalidate_column_cache(self) -> None:
        """Drop memoized column tuples after a post-construction ``fields``
        mutation (e.g. STI discriminator injection on the parent meta)."""
        self._column_names_cache = None
        self._writable_columns_cache = None
        self._assignable_columns_cache = None

    @property
    def db_default_columns(self) -> frozenset[str]:
        """Columns that carry a DB-side DEFAULT (``Field(db_default=...)``).

        When such a column has no explicit value on INSERT, it is omitted so
        PostgreSQL applies its DEFAULT; the generated value is read back via
        RETURNING. Auto (SERIAL) columns are excluded — they take the existing
        auto_field RETURNING path.
        """
        return frozenset(
            name for name, f in self.fields.items() if f.has_db_default and not f.auto
        )

    def pk_where_clause(self, start_param: int = 1) -> str:
        """Build a WHERE clause for the primary key(s).

        Returns e.g. "id = $1" for single PK or "a = $1 AND b = $2" for composite.
        """
        pks = self.pk_fields
        parts = [f"{qi(pk)} = ${start_param + i}" for i, pk in enumerate(pks)]
        return " AND ".join(parts)

    def row_where_clause(self, start_param: int = 1) -> str:
        """The WHERE that names ONE row for an instance write.

        The primary key, and on a table with a row-scope column that column
        too: ``id = $1 AND tenant_id = $2``. The scope value is bound after the
        key values (``Model._row_bind_values``). Compiled into the cached
        UPDATE/DELETE templates, so the predicate costs one bound value per
        write and nothing is rebuilt per call.
        """
        where = self.pk_where_clause(start_param)
        scope = self.row_scope_column
        if scope is None:
            return where
        return f"{where} AND {qi(scope)} = ${start_param + len(self.pk_fields)}"

    def get_fk_fields(self) -> dict[str, FieldMeta]:
        """Return all FK fields: {field_name: FieldMeta}."""
        return {name: f for name, f in self.fields.items() if f.foreign_key}


#: How many write-SQL ENTRIES — key and compiled template together — may ever
#: be pinned for ONE model.
#:
#: The two memo tables on a model's metadata are read by every ``save()``, and
#: on this interpreter a lookup in a shared table reference-counts the key the
#: TABLE holds on its way to comparing it, and the hit reference-counts the
#: entry it hands back — and unpacking that entry reference-counts the
#: statement and the column tuple inside it. Every one of those is a write to
#: memory all twenty-four server threads share, which is why the lookup
#: measured 16 % of the machine's own control across twenty-four threads and
#: 17 % across eight (extra threads were taking work away) against 102 % and
#: 87 % with each entry pinned whole. Pinning key and entry removes the
#: reference counting; it does not remove the table, which is what makes it
#: the whole fix here.
#:
#: What bounds the set is the model's own text rather than anything a request
#: carries. The UPDATE table is keyed by the writable-column tuple, so a model
#: contributes ONE key for its full column set plus one for each distinct
#: ``only()``/``defer()`` column set the program names — ``save()`` takes no
#: column argument, so there is no other way to narrow an UPDATE. The INSERT
#: table is keyed by the subset a row actually supplies, which differs from the
#: full set only where a ``Field(db_default=...)`` column is left unset, so a
#: model with no DB-side default contributes exactly one key and one with
#: ``d`` of them contributes at most ``2 ** d``.
#:
#: Sixty-four per model therefore covers a model with six DB-side defaults
#: together with every deferral shape its queries name, and the ceiling is
#: stated rather than assumed: the counter on the metadata only ever rises, so
#: at most this many entries are ever pinned for a model however many shapes it
#: eventually sees. Past it, entries are stored ordinary — correct, and
#: contended, which is the right way round for a shape a program reaches so
#: rarely that it never appeared in the first sixty-four.
_WRITE_SQL_PIN_MAX: int = 64

#: How many UPDATE shapes one model remembers. A shape is the set of columns a
#: save writes — the ones that changed since the row was read — so a model with
#: n columns has up to 2**n of them and a request can choose which. Common
#: shapes are few and are compiled first; past this many, a new shape is
#: compiled per call and never stored.
_UPDATE_SQL_SHAPES_MAX: int = 1024

#: Taken only when a write-SQL template is COMPILED, which happens once per
#: model per column shape. The hit path — what every save() after the first
#: runs — never reaches it.
_write_sql_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class WriteTemplateCacheStats:
    """What one model's write-SQL memo tables hold, and how much is pinned.

    Read on demand, for a ceiling check or a report. There is deliberately no
    per-lookup hit counter: a counter bumped on the hit path would be a shared
    write on the very path this pinning exists to take shared writes off.
    """

    insert_entries: int
    update_entries: int
    pinned: int
    pin_ceiling: int

    @property
    def pinning_is_open(self) -> bool:
        """Whether a newly compiled template for this model would be pinned."""
        return self.pinned < self.pin_ceiling


def write_template_cache_stats(meta: TableMeta) -> WriteTemplateCacheStats:
    """A snapshot of one model's write-SQL memo tables and its pin ceiling."""
    with _write_sql_lock:
        return WriteTemplateCacheStats(
            insert_entries=len(meta._insert_sql_cache),
            update_entries=len(meta._update_sql_cache),
            pinned=meta._write_sql_pinned,
            pin_ceiling=_WRITE_SQL_PIN_MAX,
        )


def _pin_write_template(key: tuple[str, ...], entry: tuple[object, ...]) -> None:
    """Pin one write-SQL memo entry whole — the key, the pair, and their parts.

    Pinning a tuple leaves its members ordinary, and both halves of this table
    are read apart rather than read as units: the lookup compares the stored
    key against a freshly built equal one, which walks both tuples' members,
    and the hit unpacks the entry into the statement and its column list. So
    the members are pinned too, one level into each tuple the entry holds —
    which is as deep as these go: a column name, an SQL string.
    """
    immortal(key)
    for name in key:
        immortal(name)
    immortal(entry)
    for member in entry:
        if member is None:
            continue
        immortal(member)
        if isinstance(member, tuple):
            for name in member:
                immortal(name)


def _store_write_template[T: "tuple[object, ...]"](
    cache: dict[tuple[str, ...], T],
    meta: TableMeta,
    key: tuple[str, ...],
    entry: T,
) -> T:
    """Install a freshly compiled write template, pinning it under the ceiling.

    Returns the entry that is actually in the table, which is not always the
    one passed in: two threads writing the same model for the first time can
    both miss and both compile, and the one that gets here second is handed the
    first one's entry rather than replacing it. That matters because the first
    entry is the PINNED one — overwriting it with an equal but ordinary pair
    would undo the pin for the life of the process while leaving every test
    that compares statements green.

    The key pinned is the one that goes INTO the table. A dictionary keeps the
    key object it was first given, so pinning the caller's key after the store
    would pin an object the table does not hold.
    """
    with _write_sql_lock:
        stored = cache.get(key)
        if stored is not None:
            return stored
        if meta._write_sql_pinned < _WRITE_SQL_PIN_MAX:
            meta._write_sql_pinned += 1
            _pin_write_template(key, entry)
        cache[key] = entry
        return entry


def insert_template(
    meta: TableMeta, columns: tuple[str, ...]
) -> tuple[str, tuple[str, ...] | None]:
    """The INSERT statement and read-back column list for one column subset.

    Every ``save()`` of a row that is not yet persisted runs this, and on all
    but the first call for a given subset it is a single read of a table the
    model owns and every server thread shares. It is a module-level function
    rather than an inline block inside ``Model._insert`` so that read can be
    measured on its own — ``benchmarks/scaling``'s ``model_save_template_lookup``
    calls exactly this — and so the INSERT and UPDATE halves of the write path
    read as one shape.

    The statement is a pure function of the column subset: which columns a row
    supplies decides the placeholder list, the column list and, through
    ``insert_returning_columns``, what the database has to hand back. So it is
    compiled once per subset and only the bind values are collected per call.
    """
    cached = meta._insert_sql_cache.get(columns)
    if cached is not None:
        return cached

    vector_columns = meta.vector_columns
    placeholders = ", ".join(
        f"${i + 1}::vector" if columns[i] in vector_columns else f"${i + 1}"
        for i in range(len(columns))
    )
    col_names = ", ".join(qi(c) for c in columns)

    if columns:
        built_sql = (
            f"INSERT INTO {qi(meta.table)} ({col_names}) VALUES ({placeholders})"
        )
    else:
        # Every column relies on a DB default — insert an all-defaults row.
        built_sql = f"INSERT INTO {qi(meta.table)} DEFAULT VALUES"

    return_cols = insert_returning_columns(meta, columns)
    if return_cols:
        built_sql += f" RETURNING {', '.join(qi(c) for c in return_cols)}"
    return _store_write_template(
        meta._insert_sql_cache, meta, columns, (built_sql, return_cols)
    )


def update_template(
    meta: TableMeta, wcols: tuple[str, ...]
) -> tuple[tuple[str, ...], str]:
    """The UPDATE statement and its SET-clause column order for one column set.

    The counterpart of :func:`insert_template` for a row that already exists,
    and the same reasoning applies: the SET clause and the PK WHERE clause are
    fully determined by the writable-column set, so they are compiled once and
    only the bind values are gathered per call. The SET parameters are
    ``$1..$N`` over the non-PK columns and the WHERE parameters continue from
    ``$N+1``.
    """
    cached = meta._update_sql_cache.get(wcols)
    if cached is not None:
        return cached

    # The key names the row and the row-scope column says whose it is; an
    # UPDATE sets neither. The scope column is matched in the WHERE instead.
    fixed = set(meta.pk_fields)
    if meta.row_scope_column is not None:
        fixed.add(meta.row_scope_column)
    cols = tuple(c for c in wcols if c not in fixed)
    vector_columns = meta.vector_columns
    set_clauses = ", ".join(
        f"{qi(col)} = ${i + 1}::vector"
        if col in vector_columns
        else f"{qi(col)} = ${i + 1}"
        for i, col in enumerate(cols)
    )
    where = meta.row_where_clause(start_param=len(cols) + 1)
    built_sql = f"UPDATE {qi(meta.table)} SET {set_clauses} WHERE {where}"
    if len(meta._update_sql_cache) >= _UPDATE_SQL_SHAPES_MAX:
        # A save writes the columns that changed, and which ones changed can
        # follow the request (a PATCH naming any subset of fields), so the
        # number of shapes is not bounded by the program. Past the ceiling a
        # shape is compiled per call and not remembered.
        return (cols, built_sql)
    return _store_write_template(meta._update_sql_cache, meta, wcols, (cols, built_sql))


class Model(_BaseModel, metaclass=ModelMeta):
    """Base model class with database integration.

    Extends _BaseModel with:
    - Meta class for table configuration
    - objects QuerySet manager for queries
    - save() / delete() instance methods
    - select_related / prefetch_related support
    - ManyToManyField support
    """

    model_config = {"extra": "ignore"}
    _loaded_from_db: bool = False
    # Columns this instance was hydrated WITHOUT, because only()/defer()
    # narrowed the SELECT. Empty for every fully-loaded instance, so the
    # class-level frozenset is shared and costs nothing per instance.
    _hyper_deferred: frozenset[str] = frozenset()
    # The row as it was read (or as this instance last wrote it), column name
    # to stored value. A loaded instance's save() compares against it and
    # writes only the columns that differ, so two copies of a row that edit
    # different columns both land. Hydration stores the record it was handed —
    # the mapping the driver built for the row — by reference: no copy, one
    # dictionary store per row. None for an instance that was never read, and
    # for one hydrated by a path that keeps no record; such an instance writes
    # every column, as all instances used to.
    _hyper_loaded: Mapping[str, object] | None = None
    # The column that scopes this model's rows, or None. A mixin that owns a
    # scope (``TenantMixin``) names its column here and defines
    # ``_row_scope_value`` / ``_scope_insert``; the table metadata reads it
    # when the class is built (``TableMeta.row_scope_column``).
    _row_scope_column: typing.ClassVar[str | None] = None
    # True on an instance a widened queryset (``unscoped()``) is creating: its
    # insert is the explicit cross-scope write ``_scope_insert`` accepts.
    _scope_operator: bool = False

    class DoesNotExist(Exception):
        """Raised when get() finds no matching row."""

        pass

    class MultipleObjectsReturned(Exception):
        """Raised when get() finds more than one matching row."""

        pass

    class Meta:
        table = None  # Override in subclass

    @classmethod
    def _derived_column_freeze(cls) -> ColumnFreeze | None:
        """The columns this model's mixins fix once a row exists.

        A mixin whose rule depends on the concrete class — a frozen interval
        ledger fixes every column but its closing ones — overrides this; it is
        merged with ``Meta.immutable_columns`` / ``Meta.mutable_columns`` when
        the class is built (see ``hyperdjango.immutable_columns``). None for a
        plain model.
        """
        return None

    @classmethod
    def _derived_constraints(cls) -> tuple[TableConstraint, ...]:
        """Table constraints this model's mixins derive for its concrete table.

        A mixin whose invariant depends on the concrete class — which columns
        form an interval ledger's key — cannot write it in its own
        ``Meta.constraints``, because that list is fixed where the mixin is
        written. It overrides this instead; what it returns is compiled with
        ``Meta.constraints``, at class creation and wherever DDL or a migration
        diff is produced. Empty for a plain model.
        """
        return ()

    @property
    def pk(self):
        """Get the primary key value (None while an auto key is unassigned).

        For composite PKs, returns a tuple of values in pk_fields order.
        For single PKs, returns the scalar value.
        """
        meta = self._meta
        if meta.is_composite_pk:
            return tuple(
                # dynamic-attr: reading this user model instance's PK columns, whose names come from meta.pk_fields at runtime
                _resolve_value(getattr(self, f, None))
                for f in meta.pk_fields
            )
        # dynamic-attr: reading this user model instance's PK column, whose name (meta.pk_field) is only known at runtime
        val = getattr(self, meta.pk_field, None)
        return _resolve_value(val)

    @property
    def pk_values(self) -> list[int | str | None]:
        """Get PK values as a flat list (works for both single and composite PKs)."""
        meta = self._meta
        # dynamic-attr: reading this user model instance's PK columns, whose names come from meta.pk_fields at runtime
        return [_resolve_value(getattr(self, f, None)) for f in meta.pk_fields]

    def _pk_bind_values(self, meta) -> list:
        """This row's PK values, in the form its PK columns store.

        ``pk_values`` gives the Python form, which is what callers comparing,
        caching or logging a key want. A parameter bound into a WHERE clause has
        to match what the column actually holds, and for a PK declared with
        ``create_field(...)`` those are not the same value — a ``UUIDField``
        attribute is a ``uuid.UUID`` while its column holds the textual form.
        A PK with no custom field takes the identical list ``pk_values`` returns.
        """
        pk_vals = self.pk_values
        custom_cols = meta.custom_field_columns
        if not custom_cols:
            return pk_vals
        bound: list = []
        for name, value in zip(meta.pk_fields, pk_vals, strict=True):
            custom = custom_cols.get(name)
            bound.append(value if custom is None else apply_to_db(custom, value))
        return bound

    def _row_bind_values(self, meta) -> list:
        """The values ``meta.row_where_clause`` binds: the key, then the scope.

        A model with no row-scope column binds its key alone — the same list
        ``_pk_bind_values`` returns, at the cost of one attribute read.
        """
        values = self._pk_bind_values(meta)
        if meta.row_scope_column is None:
            return values
        return [*values, self._row_scope_value()]

    def _row_scope_value(self) -> BindValue:
        """The row-scope value an instance write of this row must match.

        Reached only for a model whose ``_row_scope_column`` is set; the mixin
        that sets it defines what the value is and when a write is refused
        (``TenantMixin``: the active tenant, or the tenant the row was read
        in). A plain model declares no scope.
        """
        raise TypeError(f"{type(self).__name__} declares no row-scope column")

    def _row_scope_read_value(self) -> BindValue:
        """The row-scope value a read of this row BY KEY must match.

        ``refresh_from_db`` and a versioned history read name the row by its
        key; on a scoped table they match the scope column too, with the value
        the mixin that owns the scope decides (``TenantMixin``: the tenant the
        row belongs to, which inside a tenant context must be the active one).
        Reached only for a model whose ``_row_scope_column`` is set.
        """
        raise TypeError(f"{type(self).__name__} declares no row-scope column")

    @classmethod
    def _insert_scope_value(
        cls, explicit: BindValue, operator: bool, verb: str = "unscoped()"
    ) -> BindValue:
        """The row-scope value a row created from raw values takes, or a refusal.

        The rule ``_scope_insert`` applies to an instance, for a writer that
        holds only the row's values (``loaddata``). Reached only for a model
        whose ``_row_scope_column`` is set; the mixin that sets it decides.
        """
        raise TypeError(f"{cls.__name__} declares no row-scope column")

    def _scope_insert(self, operator: bool) -> None:
        """Stamp or refuse the row-scope column of a row about to be INSERTed.

        Every insert path calls it — ``save()``, ``VersionedMixin.save()``'s
        first version, ``QuerySet.bulk_create`` — before the row is prepared.
        ``operator`` is True when the write came through a queryset widened
        past its scope (``TenantQuerySet.unscoped()``), the explicit
        cross-scope verb. A plain model has no scope and nothing to do.
        """
        return

    @property
    def is_persisted(self) -> bool:
        """True if this instance has been saved to the database.

        ``_loaded_from_db`` is the authoritative signal — it is set when a row
        is hydrated from a query and after the first ``save()`` INSERT. Relying
        on it (rather than ``pk is not None``) makes detection correct for
        primary keys supplied by a DB-side default: an instance whose PK comes
        from a ``db_default`` has no pk value until the DB assigns it on INSERT,
        so it must be treated as not-yet-persisted before ``save()`` runs.
        """
        if self._loaded_from_db:
            return True
        # Fallback for instances marked persisted only by carrying PK values
        # (e.g. constructed with explicit PKs then operated on directly).
        if self._meta.is_composite_pk:
            return all(v is not None for v in self.pk)
        return self.pk is not None

    async def refresh_from_db(self, db=None, *, fields: Sequence[str] | None = None):
        """Reload this instance from the database.

        ``fields`` narrows the reload to the named columns — the explicit way to
        fetch a column that ``only()``/``defer()`` skipped. Reloaded columns are
        removed from this instance's deferred set, so they read as data again.
        Passing None reloads every column and clears the deferred set entirely.
        """
        if db is None:
            db = _resolve_instance_db(type(self), for_write=False)
        meta = self._meta
        if any(v is None for v in self.pk_values):
            raise ValueError("Cannot refresh unsaved instance")
        # The key names the row; on a scoped table the scope must match too,
        # so a stale object from another tenant reloads nothing of that
        # tenant's row — it is refused before the read (see
        # ``_row_scope_read_value``).
        pk_vals = self._pk_bind_values(meta)
        if meta.row_scope_column is not None:
            pk_vals.append(self._row_scope_read_value())
        if fields is None:
            reload_cols = meta.column_names
            select_list = "*"
        else:
            wanted = set(fields)
            unknown = sorted(wanted - set(meta.column_names))
            if unknown:
                raise ValueError(
                    f"{type(self).__name__} has no column(s) "
                    f"{', '.join(unknown)}; cannot refresh them."
                )
            # Preserve model column order and drop duplicates.
            reload_cols = [c for c in meta.column_names if c in wanted]
            if not reload_cols:
                return self
            select_list = ", ".join(qi(c) for c in reload_cols)
        where = meta.row_where_clause(start_param=1)
        sql = f"SELECT {select_list} FROM {qi(meta.table)} WHERE {where}"
        row = await db.query_one(sql, *pk_vals)
        if row:
            enum_coercers = type(self).__dhi_enum_coercers__
            custom_cols = meta.custom_field_columns
            # A container column is read back through its field's coercer, as
            # from_record reads it: a set, a tuple, members and Decimals, not
            # the JSON document's lists and strings.
            container_readers = dict(type(self).__dhi_container_reader_items__)
            # A reload is the database's answer, not a caller's assignment.
            store = owned_store(type(self))
            for col_name in reload_cols:
                if col_name not in row:
                    continue
                value = row[col_name]
                custom = custom_cols.get(col_name)
                if custom is not None:
                    value = apply_from_db(custom, value)
                enum_cls = enum_coercers.get(col_name)
                if (
                    enum_cls is not None
                    and value is not None
                    and not isinstance(value, enum_cls)
                ):
                    value = enum_cls(value)
                read = container_readers.get(col_name)
                if read is not None:
                    value = read(value)
                # dynamic-attr: writing this user model instance's column, whose name comes from meta.column_names at runtime
                store(self, col_name, value)
            if self._hyper_deferred:
                store(
                    self,
                    "_hyper_deferred",
                    self._hyper_deferred.difference(reload_cols),
                )
            # What was just read is what a later save() compares against. A
            # partial reload of an instance that kept no record leaves it
            # keeping none: the columns not reloaded have no read value.
            loaded = self._hyper_loaded
            if fields is None:
                store(self, "_hyper_loaded", row)
            elif loaded is not None:
                merged = dict(loaded)
                for col_name in reload_cols:
                    if col_name in row:
                        merged[col_name] = row[col_name]
                store(self, "_hyper_loaded", merged)
        return self

    async def save(self, db=None, *, update_fields=None, _using=None):
        """Save this model instance to the database.

        Fires pre_save/post_save signals and invalidates the query cache.

        A new instance is INSERTed. A loaded one is UPDATEd, and only in the
        columns it changed since it was read — or exactly the columns named in
        ``update_fields`` (plus the managed ``updated_at``) — never the whole
        row: two requests that loaded the same row and edited different
        columns both land, where a whole-row write let the second one silently
        restore the first one's columns. A column holding a ``dict``/``list``
        it was loaded with is always written, since its contents may have
        changed in place. The UPDATE must match the row: if it was deleted
        since it was read, ``StaleObjectError`` is raised and ``post_save`` does
        not fire.

        ``_using`` (internal) carries the originating QuerySet's ``.using()``
        binding — a string alias or ``Database`` instance — so
        ``QuerySet.create()``/``get_or_create()``/``update_or_create()`` don't
        drop the queryset's connection when they construct-then-save. When
        neither ``db`` nor ``_using`` is given, the write connection is resolved
        via the router / ``Meta.database`` (never the bare global default).
        """
        if db is None:
            if _using is not None:
                db = get_connections()[_using] if isinstance(_using, str) else _using
            else:
                db = _resolve_instance_db(type(self), for_write=True)

        meta = self._meta
        # Everything this method writes back onto the instance is the ORM's,
        # not a caller's: the discriminator, the key the database generated,
        # and the flag that says the row exists. `owned_store` is how those
        # reach a model that refuses a caller's assignments.
        store = owned_store(type(self))

        # Auto-set STI discriminator column on insert
        if meta.sti_column and meta.sti_type:
            # dynamic-attr: setting this user model instance's STI discriminator column, whose name (meta.sti_column) is only known at runtime
            store(self, meta.sti_column, meta.sti_type)

        # Determine insert vs update:
        # _loaded_from_db is the authoritative flag — set when instance comes from a query.
        # New instances (from constructor or first save) always insert.
        # After first save, _loaded_from_db is set, so subsequent saves update.
        is_update = self._loaded_from_db

        created = not is_update
        if update_fields is not None:
            if created:
                raise ValueError(
                    f"{type(self).__name__}.save(update_fields=...) names columns "
                    f"of a row that does not exist yet; save() it first"
                )
            update_fields = _named_update_columns(type(self), meta, update_fields)
            if not update_fields:
                return self
        if created:
            # The row's scope (tenant) is stamped or refused before anything
            # observes the row, so a pre_save receiver sees the owner it will
            # be written with. An update never re-stamps: its WHERE matches the
            # scope instead (``_row_scope_value``).
            self._scope_insert(self._scope_operator)

        await pre_save.send(sender=type(self), instance=self, created=created)

        if is_update:
            await self._update(db, meta, update_fields)
        else:
            result = await self._insert(db, meta)
            if meta.auto_field and result is not None:
                # dynamic-attr: assigning the DB-generated value onto this user model instance's auto column, whose name (meta.auto_field) is only known at runtime
                store(self, meta.auto_field, result)
            store(self, "_loaded_from_db", True)

        # Announced once the row is visible to everyone: now when no
        # transaction is open on ``db``, else after its outermost COMMIT —
        # never for a write a rollback (or the rollback of the savepoint it
        # ran in) then undoes, and never while other connections still read
        # the old row, which is when a receiver that drops a cache would let
        # a concurrent reader refill it with that old row. A failing receiver
        # cannot abort the committed save; it is dispatched robustly and
        # logged loudly. ``using`` still names the connection the write went
        # through, for a receiver that reads or writes beside it.
        await post_save.send_after_commit(
            type(self), db=db, instance=self, created=created, using=db
        )

        return self

    async def _insert(self, db, meta):
        """INSERT this instance.

        Columns with a DB-side default (``Field(db_default=...)``) whose value
        is unset are omitted so PostgreSQL applies the DEFAULT — including a
        primary key defaulting to a DB expression (e.g. gen_random_uuid()).
        EVERY omitted column is read back via RETURNING and assigned to the
        instance, so the saved object reflects what the database actually
        stored, alongside the SERIAL auto_field.
        """
        columns, values = self._prepare_insert_values(meta)

        # The INSERT string + read-back column are a pure function of the column
        # subset present on this row, so compile once per distinct subset and
        # reuse. Only `values` is collected per call.
        sql, return_cols = insert_template(meta, columns)
        store = owned_store(type(self))
        # What this INSERT wrote is what a later save() of the instance compares
        # against, in the form the row holds it — the bound values, plus every
        # value the database supplied and handed back.
        written = dict(zip(columns, values))

        if not return_cols:
            await db.execute(sql, *values)
            store(self, "_hyper_loaded", written)
            return None

        if len(return_cols) == 1:
            # Single-column read-back (the common SERIAL INSERT) keeps the
            # scalar fast path — one value off the wire, no row dict.
            return_field = return_cols[0]
            result = await db.query_val(sql, *values)
            # Assign the server-generated value back onto the instance so the
            # saved object reflects the DB value (pk + is_persisted correct).
            # dynamic-attr: writing this user model instance's returned column, whose name (``return_field``) is only known at runtime
            store(self, return_field, result)
            written[return_field] = result
            store(self, "_hyper_loaded", written)
            return result

        row = await db.query_one(sql, *values)
        if row is None:
            return None
        self._apply_returned_row(row, return_cols)
        for col in return_cols:
            written[col] = row[col]
        store(self, "_hyper_loaded", written)
        return row[return_cols[0]]

    def _prepare_insert_values(self, meta) -> tuple[tuple[str, ...], list]:
        """Resolve this instance into an INSERT column tuple and bind values.

        The single definition of what one row contributes to an INSERT, shared
        by ``save()`` and ``QuerySet.bulk_create`` so the two cannot drift:

        - ``_resolve_value`` converts an ``enum.Enum`` to its ``.value``,
          which is what the wire protocol accepts;
        - a ``VectorField`` value is rewritten to pgvector's bracket literal,
          since the generic list path emits PostgreSQL array syntax that
          pgvector rejects;
        - a ``Field(db_default=...)`` column with no value is DROPPED, so the
          database applies its DEFAULT instead of receiving an explicit NULL
          that would override it;
        - a column declared with ``create_field(...)`` is translated by its own
          custom field, so what reaches the wire is what the field says the
          column stores — the ciphertext of an ``EncryptedField``, the interval
          literal of a ``DurationField``, the domain-lowered form of an
          ``EmailField``. Applied here rather than in ``save()`` so the bulk
          path cannot store a different value than the single-row path.

        - a single-table model's discriminator is written onto the row here,
          whichever writer got it here. ``save()`` stamps it before its
          ``pre_save`` signal as well, but ``bulk_create`` and the versioned
          mixin's own save never pass through ``save()``, and a child row that
          carries the column default instead of its own type is a row its own
          queryset, which filters by that type, can never find.

        Resolving once per column (rather than once for the db_default test and
        again for the value list) also halves the attribute reads per row.
        """
        sti_type = meta.sti_type
        if sti_type is not None:
            # dynamic-attr: setting this user model instance's STI discriminator column, whose name (meta.sti_column) is only known at runtime
            owned_store(type(self))(self, meta.sti_column, sti_type)
        db_default_cols = meta.db_default_columns
        vector_cols = meta.vector_columns
        custom_cols = meta.custom_field_columns
        tz_cols = meta.timestamptz_columns
        model_cls = type(self)
        container_cols = model_cls.__dhi_stored_container_columns__
        json_writers = model_cls.__dhi_container_writers__
        checked = _validated_columns(self, meta.writable_columns)
        columns: list[str] = []
        values: list = []
        for col in meta.writable_columns:
            value = _resolve_value(checked[col])
            if value is None and col in db_default_cols:
                continue
            if container_cols and col in container_cols:
                value = stored_container_value(json_writers, col, value)
            if tz_cols and col in tz_cols:
                refuse_naive_instant(type(self).__name__, col, value)
            if vector_cols and col in vector_cols:
                value = _format_vector(value)
            if custom_cols:
                custom = custom_cols.get(col)
                if custom is not None:
                    value = apply_to_db(custom, value)
            columns.append(col)
            values.append(value)
        return tuple(columns), values

    def _validated_write(self, columns: tuple[str, ...]) -> dict[str, object]:
        """This instance's values for ``columns``, through the field validators.

        The entry the queryset's instance writers (``bulk_update``) take into
        the same check ``save()`` and ``bulk_create`` run; see
        :func:`_validated_columns`. Raises ``ValidationErrors`` naming every
        column that fails, before anything is written.
        """
        return _validated_columns(self, columns)

    def _stamp_managed_columns(self) -> None:
        """Fill the columns this ORM maintains on the instance's behalf.

        A plain model has none, so the base implementation is a no-op and the
        call costs one dispatch. ``TimestampMixin`` overrides it to set
        ``created_at``/``updated_at``, and its ``save()`` reaches the override
        on the way to ``super().save()``.

        ``QuerySet.bulk_create`` calls this DIRECTLY, once per instance, before
        it prepares the row — because a bulk insert never goes through
        ``save()`` at all. Without it a bulk-created row went to the wire with
        an explicit NULL in both timestamp columns while an identically-shaped
        ``.save()`` row carried real values, and the mixin is mandatory on
        every model here, so that silence reached every bulk insert in the
        platform.

        Deliberately the ORM's job rather than a column DEFAULT: the value then
        has ONE source (the native UTC clock, the same read ``save()`` makes),
        it lands on the in-memory instance as well as in the row so
        ``obj.created_at`` is readable straight after the insert, and it works
        for a model whose column carries no database default — which is every
        model carrying the mixin, since it declares plain nullable columns.
        """
        return

    def _stamp_partial_update(self, named: frozenset[str]) -> tuple[str, ...]:
        """Refresh the managed columns a PARTIAL update of this row must move.

        Returns the column names it stamped, so the caller can widen its SET
        clause by exactly those and nothing else. A plain model maintains none,
        so the base implementation is a no-op returning an empty tuple.

        This is the counterpart to ``_stamp_managed_columns`` for the path that
        writes a named subset of a row that already exists, rather than the
        whole of a row that does not. The two differ in which columns move:
        a partial update must NOT touch ``created_at`` (the row was created
        once, and that was not now), while it must still move ``updated_at``,
        because "this row changed" is exactly what happened.

        ``named`` is the field set the caller asked to write. A column that
        appears in it is being stated deliberately — a backfill, a restore, an
        import that carries its own timestamps — so the stamp stands down and
        the caller's value goes to the wire untouched.
        """
        return ()

    @classmethod
    def _stamp_set_based_update(cls, named: Collection[str]) -> dict[str, datetime]:
        """The managed columns a set-based UPDATE of this model's rows must move.

        The class-level counterpart of ``_stamp_partial_update`` for
        ``QuerySet.update()``, which takes no instances: it returns the extra
        SET assignments, not a stamped instance. A plain model maintains none.
        A column named in ``named`` is being written on purpose and is left to
        the caller.
        """
        return {}

    def _apply_returned_row(self, row, return_cols: tuple[str, ...]) -> None:
        """Assign a RETURNING row back onto this instance.

        Enum columns are coerced to their member, and a custom field's column is
        translated back out of its stored form, exactly as hydration does — so
        an instance that was just saved compares equal to one that was read.
        """
        enum_coercers = type(self).__dhi_enum_coercers__
        custom_cols = self._meta.custom_field_columns
        # What the database returned is the database's, not a caller's.
        store = owned_store(type(self))
        for col in return_cols:
            value = row[col]
            custom = custom_cols.get(col)
            if custom is not None:
                value = apply_from_db(custom, value)
            enum_cls = enum_coercers.get(col)
            if (
                enum_cls is not None
                and value is not None
                and not isinstance(value, enum_cls)
            ):
                value = enum_cls(value)
            # dynamic-attr: writing this user model instance's returned columns, whose names come from the cached RETURNING list at runtime
            store(self, col, value)

    def record_authority_write(self, **values: BindValue) -> None:
        """Make this instance describe the row an owned column's writer just
        wrote: the attribute AND the record a later ``save()`` compares
        against, so that save does not read the owner's change as its own
        and refuse it.

        Called by the owning service (``Meta.write_authority`` with
        ``columns``) after its own write, on an instance it holds; every name
        must be an owned column.
        """
        authority = self._meta.write_authority
        owned = authority.columns if authority is not None else frozenset()
        stray = sorted(values.keys() - owned)
        if stray:
            raise ValueError(
                f"{type(self).__name__}.record_authority_write: {stray} are not "
                f"columns its Meta.write_authority owns"
            )
        store = owned_store(type(self))
        for name, value in values.items():
            # dynamic-attr: the owned column names are data (the declaration), checked above
            store(self, name, value)
        loaded = self._hyper_loaded
        if loaded is not None:
            store(self, "_hyper_loaded", {**loaded, **values})

    def _refuse_frozen_changes(
        self,
        freeze: ColumnFreeze,
        wcols: tuple[str, ...],
        update_fields: frozenset[str] | None,
    ) -> None:
        """Refuse this save before it is sent when it changes a fixed column.

        Only a change the ORM can see is refused here: a column this save
        writes whose value differs from the loaded record's, or — with no
        record of the read — one ``update_fields`` names. A column whose
        attribute is still the very object it was read as (a dict or list
        possibly changed in place) goes to the database, whose trigger
        compares the values. An instance with no loaded record and no
        ``update_fields`` writes its whole row, and the trigger decides for
        every column of it.
        """
        loaded = self._hyper_loaded
        if loaded is None and update_fields is None:
            return
        custom_cols = self._meta.custom_field_columns
        known: list[str] = []
        for column in wcols:
            if loaded is None:
                known.append(column)
                continue
            # dynamic-attr: reading this user model instance's columns, whose names come from meta at runtime
            current = getattr(self, column)
            stored = loaded.get(column, _NOT_LOADED)
            if current is stored or _unchanged_since_load(
                current, stored, custom_cols.get(column) if custom_cols else None
            ):
                continue
            known.append(column)
        sealed = (
            freeze.seal is not None
            and loaded is not None
            and loaded.get(freeze.seal) is not None
        )
        refuse_frozen_save(type(self), self.pk, known, sealed=sealed)

    async def _update(self, db, meta, update_fields: frozenset[str] | None = None):
        """UPDATE the columns of this row that this write owns.

        Which columns: those named by ``update_fields`` plus the managed columns
        a partial write moves (``updated_at``); otherwise, for an instance that
        kept the record it was read from, the columns whose value differs from
        it; otherwise every writable column. Handles single and composite PKs.

        The statement must match the row. An UPDATE that matches nothing means
        the row this instance stands for is gone — deleted, or its key changed —
        and reporting success for it is how a deleted row used to be "saved"
        and announced by ``post_save``. That is ``StaleObjectError``.
        """
        # The UPDATE string (SET clause + PK WHERE) is fully determined by the
        # column set, so compile once per set and reuse — only `values` is
        # gathered per call. The SET-clause params are $1..$N over the non-PK
        # columns and the WHERE params start at $N+1.
        wcols = meta.writable_columns
        deferred = self._hyper_deferred
        if update_fields is not None:
            if deferred and not deferred.isdisjoint(update_fields):
                raise ValueError(
                    f"{type(self).__name__}.save(update_fields=...) names "
                    f"{sorted(deferred & update_fields)}, which only()/defer() "
                    f"did not load; refresh_from_db(fields=...) them first"
                )
            stamped = self._stamp_partial_update(update_fields)
            wanted = update_fields.union(stamped) if stamped else update_fields
            wcols = tuple(c for c in wcols if c in wanted)
        else:
            loaded = self._hyper_loaded
            if loaded is not None:
                custom_cols = meta.custom_field_columns
                wcols = tuple(
                    c
                    for c in wcols
                    if c not in deferred
                    and not _unchanged_since_load(
                        # dynamic-attr: reading this user model instance's columns, whose names come from meta at runtime
                        getattr(self, c),
                        loaded.get(c, _NOT_LOADED),
                        custom_cols.get(c) if custom_cols else None,
                    )
                )
            elif deferred:
                # An only()/defer() instance holds no value for the skipped
                # columns, so they are left out of the SET clause rather than
                # written back as placeholders.
                wcols = tuple(c for c in wcols if c not in deferred)
        authority = meta.write_authority
        if authority is not None and authority.columns:
            # A column-scoped authority's columns are its owner's to write:
            # the owner does more than store the value (audits it, ends
            # sessions, moves a generation), and a save() that wrote the
            # column would do none of it. Refused from the very column set
            # this UPDATE would write, so a save that leaves them as read
            # writes the rest of the row as usual.
            refuse_owned_save(type(self), self.pk, wcols)
        freeze = meta.column_freeze
        if freeze is not None:
            self._refuse_frozen_changes(freeze, wcols, update_fields)
        if not wcols:
            # Nothing changed, so there is nothing to write — but the row must
            # still be there for this to be a save of it.
            await self._require_row(db, meta)
            return
        columns, sql = update_template(meta, wcols)
        if not columns:
            # Only key columns differ; the SET clause would be empty. Whether
            # the row the key now names exists is the whole question.
            await self._require_row(db, meta)
            return

        checked = _validated_columns(self, columns)
        values = [_resolve_value(checked[col]) for col in columns]
        model_cls = type(self)
        container_cols = model_cls.__dhi_stored_container_columns__
        if container_cols:
            json_writers = model_cls.__dhi_container_writers__
            for i, col in enumerate(columns):
                if col in container_cols:
                    values[i] = stored_container_value(json_writers, col, values[i])
        if meta.timestamptz_columns:
            for i, col in enumerate(columns):
                if col in meta.timestamptz_columns:
                    refuse_naive_instant(type(self).__name__, col, values[i])
        if meta.vector_columns:
            for i, col in enumerate(columns):
                if col in meta.vector_columns:
                    values[i] = _format_vector(values[i])
        custom_cols = meta.custom_field_columns
        if custom_cols:
            for i, col in enumerate(columns):
                custom = custom_cols.get(col)
                if custom is not None:
                    values[i] = apply_to_db(custom, values[i])

        written = dict(zip(columns, values))
        # The WHERE names the row: its key, and on a scoped table its scope.
        values.extend(self._row_bind_values(meta))

        replaced = replaced_file_columns(meta, columns) if meta.file_columns else ()
        if replaced:
            # A file column is written: the statement returns the path the row
            # held before (not this instance's idea of it, which may be stale),
            # and a replaced file is removed once the write commits — the same
            # rule a delete follows.
            rows = await db.query(sql + replaced_files_returning(replaced), *values)
            await discard_replaced_files(meta, rows, replaced, db)
            matched = len(rows)
        else:
            matched = await db.execute(sql, *values)
        if not matched:
            raise StaleObjectError(
                f"{type(self).__name__} row no longer exists; it was deleted "
                f"(or its key changed) since it was read"
            )
        # The row now holds what was just written; the next save compares
        # against that. A new mapping, never an update of the old one: the old
        # one is the driver's record, which other instances may share.
        loaded = self._hyper_loaded
        if loaded is not None:
            written = {**loaded, **written}
        owned_store(type(self))(self, "_hyper_loaded", written)

    async def _require_row(self, db, meta) -> None:
        """Raise ``StaleObjectError`` unless the row this instance names exists."""
        where = meta.row_where_clause(start_param=1)
        found = await db.query_one(
            f"SELECT 1 AS present FROM {qi(meta.table)} WHERE {where}",
            *self._row_bind_values(meta),
        )
        if found is None:
            raise StaleObjectError(
                f"{type(self).__name__} row no longer exists; it was deleted "
                f"(or its key changed) since it was read"
            )

    async def delete(self, db=None) -> int:
        """Delete this model instance from the database.

        Fires pre_delete/post_delete signals and invalidates the query cache.
        Handles both single and composite PKs.

        Returns how many rows went (0 or 1). ``post_delete`` fires only when
        the row was actually there: announcing the deletion of a row that did
        not exist sent every receiver — cache invalidation, audit, cascades —
        after a change that never happened.
        """
        refuse_frozen_delete(type(self), "delete")
        if db is None:
            db = _resolve_instance_db(type(self), for_write=True)

        meta = self._meta
        # The key and, on a scoped table, the scope the row must be in — a
        # write aimed at another scope's row is refused here, before any
        # receiver hears of it.
        pk_vals = self._row_bind_values(meta)

        await pre_delete.send(sender=type(self), instance=self)

        # The DELETE string depends only on the (fixed) table, key and scope
        # column, so compile it once and reuse; only the values change per call.
        sql = meta._delete_sql_cache
        if sql is None:
            where = meta.row_where_clause(start_param=1)
            sql = f"DELETE FROM {qi(meta.table)} WHERE {where}"
            meta._delete_sql_cache = sql
        if meta.file_columns:
            # The row names stored files: the statement returns the paths the
            # row held (not this instance's, which may be stale or deferred),
            # and they are removed once the delete commits.
            rows = await db.query(sql + file_returning_clause(meta), *pk_vals)
            deleted = len(rows)
            await discard_deleted_row_files(meta, rows, db)
        else:
            deleted = await db.execute(sql, *pk_vals)
        if not deleted:
            return 0

        # Announced once the deletion is visible — now, or after the COMMIT
        # of the transaction it ran in (see save()). Dispatched robustly so a
        # failing receiver cannot un-delete the row; logged loudly.
        await post_delete.send_after_commit(type(self), db=db, instance=self, using=db)
        return deleted

    @classmethod
    def from_record(cls, record):
        """Create a model instance from a database record.

        Fast path: for models with no custom validators, post_init hooks,
        or nested BaseModel fields, this bypasses ``__init__`` entirely.
        Since pg.zig returns natively-typed Python values and DB-level
        constraints were enforced on write, re-running validators on
        read is pure overhead.

        **Bulk assignment**: the row is turned into the instance's whole
        ``__dict__`` in one C-level copy rather than 25+ Python ``setattr``
        calls — the change that took this path from ~3.1 μs/call to ~1.2 μs.
        The callers of ``from_record`` (QuerySet._populate_results, M2M,
        prefetch_related, public_id lookups) always pass records
        containing exactly the model's columns; annotation/joined paths
        go through separate code paths that construct instances via
        ``self._model(**model_data)``.

        **The dictionary is built and then given, not asked for and filled.**
        Asking a fresh instance for its ``__dict__`` materialises one, and
        materialising takes a reference on the shared keys object the CLASS
        owns — one word every thread holding an instance of that model shares.
        Every row of every result set went through it, and it ran BACKWARDS:
        0.76x across twenty-four threads where the same fill into an ordinary
        dict that is handed over afterwards runs at 5.83x. The row arrives as
        a mapping already, so the copy that used to be an ``update`` into the
        instance is now the construction of the mapping itself and the path is
        no longer than it was.

        Slow path (custom validators or post_init): falls back to
        full ``__init__`` so developer-defined validation still runs.

        **Custom-field columns**: a column declared with ``create_field(...)``
        holds the value its field says the column holds, which is not the value
        an attribute is supposed to give — an ``EncryptedField`` column holds
        ciphertext. Its field translates it back, on BOTH paths, and the fast
        path keeps its wholesale ``dict.update`` and pays one dispatch per such
        column afterwards. A model declaring no custom field iterates an empty
        mapping and is unchanged, which is why the fast-path gate does not have
        to exclude custom fields to stay correct.
        """
        if cls.__dhi_from_record_fast__:
            # One C-level copy of the row, into a mapping nothing else holds.
            d = dict(record)
            # Pydantic bookkeeping fields. The names come off the class as a
            # TUPLE, not the frozenset beside it: a set built from a shared
            # frozenset takes that frozenset's lock once per row.
            d["__pydantic_fields_set__"] = set(cls.__dhi_field_names_tuple__)
            d["__pydantic_private__"] = None
            d["__pydantic_extra__"] = None
            d["_loaded_from_db"] = True
            # The record itself is what save() compares against later: kept by
            # reference, never mutated, so tracking what changed costs this one
            # store per row and nothing per assignment.
            d["_hyper_loaded"] = record
            # Enum coercion: overwrite enum fields with their enum instances
            # so `model.status == SomeEnum.X` comparisons work. Typically
            # 0-3 entries per model.
            for field_name, enum_cls in cls.__dhi_enum_coercer_items__:
                value = d[field_name]
                if value is not None and not isinstance(value, enum_cls):
                    d[field_name] = enum_cls(value)
            # Container columns whose elements are stored as their JSON form.
            # Gated on the tuple, empty for almost every model.
            readers = cls.__dhi_container_reader_items__
            if readers:
                for field_name, read in readers:
                    d[field_name] = read(d[field_name])
            # One truth test instead of an items() view per row. This method is
            # called once per row of every result set, and the mapping is empty
            # for the overwhelming majority of models — the same gate every
            # other custom-column site in this file already uses.
            custom_cols = cls._meta.custom_field_columns
            if custom_cols:
                for field_name, custom in custom_cols.items():
                    d[field_name] = apply_from_db(custom, d[field_name])
            instance = object.__new__(cls)
            # The mapping is handed over by the interpreter's own store.
            #
            # Hydration is not an assignment anybody made, so it must not enter
            # ``BaseModel.__setattr__``, which exists to honour frozen fields
            # and validate-on-assignment. On the classes that reach here it has
            # nothing to honour and is not there at all: a class that guards
            # nothing hands ``__setattr__`` back to ``object`` when it is
            # compiled, which makes ``instance.__dict__ = d`` a plain
            # ``STORE_ATTR`` into the interpreter's generic setter with no
            # Python frame and no descriptor call in between. That is what
            # ``__dhi_store_is_objects__`` reports, decided once per class.
            #
            # Written as ``object_setattr(instance, "__dict__", d)`` it was a
            # CALL of a wrapper descriptor instead, which is the shape the
            # per-write audit retired from the attribute path: the store the
            # interpreter performs runs at 2.4 M/s on one thread against
            # 1.7 M/s for the same store made by calling the wrapper, and the
            # call reads a module global per row on top of that.
            #
            # A class that DOES guard something — a frozen model, one that
            # asked for validate-on-assignment, one carrying a ``__setattr__``
            # its author wrote — keeps its override, and the store has to go
            # around it or it would be refused or revalidated per row. That is
            # the one place the wrapper call is still the right answer, and it
            # is taken once per row only by such a class.
            if cls.__dhi_store_is_objects__:
                instance.__dict__ = d
            else:
                object_setattr(instance, "__dict__", d)
            return instance

        # Slow path for models with custom validators or post_init hooks.
        # The record is translated BEFORE __init__ sees it: __init__ validates
        # against what the field accepts, and a stored value is frequently not
        # in that form.
        data = dict(record)
        custom_cols = cls._meta.custom_field_columns
        if custom_cols:
            for field_name, custom in custom_cols.items():
                if field_name in data:
                    data[field_name] = apply_from_db(custom, data[field_name])
        instance = cls(**data)
        # Marking a row as loaded is this method's own bookkeeping, and the
        # constructor above has already run every guard the class declares.
        store = owned_store(cls)
        store(instance, "_loaded_from_db", True)
        store(instance, "_hyper_loaded", record)
        return instance

    @classmethod
    def from_partial_record(cls, record, deferred: DeferredSpec):
        """Create an instance from a record that is missing some columns.

        Used by ``only()``/``defer()`` hydration. Differs from ``from_record``
        in three ways, each of which exists because the record is partial:

        - the enum-coercion loop is guarded by membership, so a model carrying
          an enum field no longer raises ``KeyError`` for a column the query
          did not select;
        - ``__pydantic_fields_set__`` reflects the columns actually present
          rather than claiming every field was supplied;
        - each unloaded column is filled with a ``DeferredColumn`` placeholder
          that raises ``DeferredFieldError`` on use, instead of falling through
          to the class-level declared default and silently reading as data;
        - the custom-field translation is applied only to the columns the record
          carries, so a deferred one keeps its placeholder rather than being
          handed to a field that would refuse it.

        Validators and ``model_post_init`` are not run: a partial record cannot
        satisfy them, and the values it does carry were already validated on
        write.
        """
        # Built first, handed over last, for the reason ``from_record`` states:
        # materialising a fresh instance's ``__dict__`` takes a reference on the
        # class's shared keys and does not parallelise.
        d = dict(record)
        d.update(deferred.placeholders)
        d["__pydantic_fields_set__"] = set(record)
        d["__pydantic_private__"] = None
        d["__pydantic_extra__"] = None
        d["_loaded_from_db"] = True
        d["_hyper_loaded"] = record
        d["_hyper_deferred"] = deferred.names
        for field_name, enum_cls in cls.__dhi_enum_coercer_items__:
            if field_name not in record:
                continue
            value = d[field_name]
            if value is not None and not isinstance(value, enum_cls):
                d[field_name] = enum_cls(value)
        readers = cls.__dhi_container_reader_items__
        if readers:
            for field_name, read in readers:
                if field_name in record:
                    d[field_name] = read(d[field_name])
        # Gated on the mapping, not iterated blind: this runs once per row.
        custom_cols = cls._meta.custom_field_columns
        if custom_cols:
            for field_name, custom in custom_cols.items():
                if field_name in record:
                    d[field_name] = apply_from_db(custom, d[field_name])
        instance = object.__new__(cls)
        # The interpreter's own store, for the reason ``from_record`` states:
        # a class that guards nothing has no ``__setattr__`` to enter, and a
        # class that guards something must not have this one enter it.
        if cls.__dhi_store_is_objects__:
            instance.__dict__ = d
        else:
            object_setattr(instance, "__dict__", d)
        return instance

    @classmethod
    def from_validated_data(cls, data: dict[str, object]):
        """Build an instance from a dict a batch validator has already accepted.

        ``QuerySet.bulk_create_validated`` runs the SIMD batch validator over a
        whole list of dicts in one native call, which checks exactly what
        ``__init__``'s per-field validators check: presence of required fields,
        declared types, and the string/int/float constraints compiled onto the
        field. Handing those dicts back to ``__init__`` re-runs all of it. This
        constructor does the residue instead — the three things ``__init__``
        does that validation does not:

        - keys the caller omitted are filled from the field's default (a
          ``default_factory`` is called, and a mutable literal default is
          deep-copied so two rows never share one list);
        - keys the caller supplied that are not fields are dropped, matching
          ``extra="ignore"``;
        - an enum-typed field is coerced to its member, so ``row.status ==
          Status.X`` holds and ``_prepare_insert_values`` puts ``.value`` on
          the wire.

        Enum coercion is also the one check the batch validator does not make
        (a compiled spec sees the underlying scalar type), so an unmappable
        value raises ``ValidationErrors`` here with the same field/message
        shape ``__init__`` would have produced. The caller turns that into a
        per-row error rather than letting it escape the batch.

        Only valid for a class whose ``__dhi_bulk_construct_fast__`` is True:
        a model with custom validators, a ``model_post_init`` hook, a nested
        model field, a field alias, or a non-ignore ``extra`` mode still needs
        the full ``__init__``.
        """
        field_names = cls.__dhi_field_names_set__
        # Filled while it is still an ordinary mapping and given to the
        # instance at the end, for the reason ``from_record`` states.
        d: dict[str, object] = {}
        supplied: set[str] = set()
        for key, value in data.items():
            if key in field_names:
                d[key] = value
                supplied.add(key)
        for name, default, default_factory, mutable in cls.__dhi_construct_defaults__:
            if name in supplied:
                continue
            if default_factory is not None:
                d[name] = default_factory()
            elif mutable:
                d[name] = fresh_default(default)
            else:
                d[name] = default
        d["__pydantic_fields_set__"] = supplied
        d["__pydantic_private__"] = None
        d["__pydantic_extra__"] = None
        for field_name, enum_cls in cls.__dhi_enum_coercer_items__:
            value = d.get(field_name)
            if value is None or isinstance(value, enum_cls):
                continue
            try:
                d[field_name] = enum_cls(value)
            except ValueError:
                raise ValidationErrors(
                    [
                        ValidationError(
                            field_name,
                            f"Invalid {enum_cls.__name__} value: {value!r}",
                        )
                    ]
                ) from None
        for field_name, read in cls.__dhi_container_reader_items__:
            if field_name not in d:
                continue
            try:
                d[field_name] = read(d[field_name])
            except ValueError as exc:
                raise ValidationErrors(
                    [ValidationError(field_name, str(exc))]
                ) from None
            except ValidationErrors as exc:
                # A nested model element's failures, named by their path
                # inside the container; each is named under this field.
                raise ValidationErrors(
                    [
                        ValidationError(f"{field_name}.{e.field}", e.message)
                        for e in exc.errors
                    ]
                ) from None
        instance = object.__new__(cls)
        # The interpreter's own store, for the reason ``from_record`` states.
        if cls.__dhi_store_is_objects__:
            instance.__dict__ = d
        else:
            object_setattr(instance, "__dict__", d)
        return instance

    def to_dict(
        self,
        *,
        exclude: set[str] | None = None,
        include: set[str] | None = None,
    ) -> dict[str, object]:
        """Convert this model instance to a plain dict.

        By default, includes all fields EXCEPT those marked with
        ``Field(exclude=True)`` (e.g., ``password_hash``). Override with
        the ``include`` or ``exclude`` parameters.

        Args:
            exclude: Field names to omit (adds to any Field(exclude=True) fields).
            include: If set, ONLY include these fields (overrides all exclusions).

        Usage:
            user_dict = user.to_dict()                           # all non-excluded fields
            user_dict = user.to_dict(exclude={"password_hash"})  # explicit exclusion
            user_dict = user.to_dict(include={"id", "username"}) # only these fields
        """
        meta = self._meta
        result: dict[str, object] = {}
        # Pre-computed at class creation — no per-call isinstance/getattr checks
        default_excluded = meta.excluded_fields
        # A column only()/defer() left unloaded has no value to report; omitting
        # it is the honest answer, and it keeps the DeferredColumn placeholder
        # out of serializers and JSON responses.
        deferred = self._hyper_deferred
        for field_name in meta.fields:
            if field_name in deferred:
                continue
            if include is not None:
                if field_name not in include:
                    continue
            else:
                if field_name in default_excluded:
                    continue
            if exclude is not None and field_name in exclude:
                continue
            # dynamic-attr: reading this user model instance's field, whose name comes from meta.fields at runtime
            result[field_name] = _resolve_value(getattr(self, field_name, None))
        return result


# ── DDL Generation ────────────────────────────────────────────────────────
#
# Single source of truth for generating CREATE TABLE from Model _meta.
# Used by `hyper setup` (cli.py) and directly by tests/code via
# create_table_for_model().


def _python_default_to_sql(default_val) -> str | None:
    """Convert a Python field default to a SQL DEFAULT clause value.

    Returns None if the value has no meaningful default (sentinel or None).
    """
    if type(default_val).__name__ == "object" or default_val is None:
        return None
    if isinstance(default_val, enum.Enum):
        # A member is stored as its value, so its default is its value's
        # literal: ``20`` for an int-valued member in its integer column,
        # ``'draft'`` for a str-valued one.
        return _python_default_to_sql(default_val.value)
    if isinstance(default_val, bool):
        return "TRUE" if default_val else "FALSE"
    if isinstance(default_val, (int, float)):
        return str(default_val)
    if isinstance(default_val, decimal.Decimal):
        # The default of a NUMERIC column is a Decimal, and ``str()`` of a
        # finite one IS the SQL literal that parses back to the same value
        # exactly — which is the whole reason such a column is NUMERIC rather
        # than a float. Without this branch a Decimal reached neither the int
        # nor the float test and fell through to "no default", so a NOT NULL
        # money column was created with none and no INSERT could omit it. A
        # non-finite Decimal (NaN, Infinity) is not a value the column can
        # hold, so it yields no default rather than a literal the CREATE TABLE
        # would refuse.
        if not default_val.is_finite():
            return None
        return str(default_val)
    if isinstance(default_val, str):
        # EVERY string default is emitted as a quoted SQL literal, whatever its
        # text ends in. A previous heuristic passed a string ending in "()"
        # through as raw SQL so that ``default="now()"`` became a function call,
        # which meant an ordinary label — ``"see notes ()"`` — was spliced into
        # the DDL unquoted and PostgreSQL refused the whole CREATE TABLE. The
        # declared default is a VALUE; a database-side EXPRESSION is asked for
        # explicitly with ``Field(db_default=DatabaseDefault("now()"))``, which
        # is unambiguous and cannot be triggered by the contents of a string.
        if default_val == "":
            return "''"
        escaped = default_val.replace("'", "''")
        return f"'{escaped}'"
    if isinstance(default_val, (dict, frozendict, list)):
        # A dict/list default belongs to a JSON/JSONB column, and the literal
        # that carries it is its JSON text. Emitting a fixed "'{}'" wrote the
        # EMPTY object into the schema whatever the model declared, with no sign
        # anywhere: every row that omitted the column got {} instead of the
        # declared default, and the migration differ faithfully preserved the
        # wrong value. `sort_keys` keeps the emitted DDL byte-stable across runs
        # so the differ sees no drift from dict ordering alone.
        return "'" + _json.dumps(default_val, sort_keys=True).replace("'", "''") + "'"
    return None


def _jsonb_key_order(key: str) -> tuple[int, bytes]:
    """jsonb's object-key order: byte length first, then the bytes."""
    encoded = key.encode()
    return (len(encoded), encoded)


def _jsonb_text(value: object) -> str:
    """The JSON text of ``value`` exactly as PostgreSQL's jsonb prints it.

    A JSON column's DEFAULT is a JSON document, and the catalog hands it back
    through jsonb's output function: object keys ordered by byte length and
    then bytewise, ``", "`` and ``": "`` separators, non-ASCII characters
    unescaped, and a number printed as the NUMERIC it was parsed into
    (``1e+20`` comes back ``100000000000000000000``). Rendering the model's
    default in that same form is what makes the migration differ read the
    table it created as unchanged, rather than as a ``SET DEFAULT`` to the
    same document spelled differently, on every run.

    A value JSON cannot carry — a non-finite number, a non-str object key, an
    object of another type — is refused by name: no column can default to it.
    """
    if value is None:
        return "null"
    if isinstance(value, enum.Enum):
        return _jsonb_text(value.value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"a JSON column cannot default to {value!r}")
        return format(decimal.Decimal(repr(value)), "f")
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            raise ValueError(f"a JSON column cannot default to {value!r}")
        return format(value, "f")
    if isinstance(value, str):
        return _json.dumps(value, ensure_ascii=False)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_jsonb_text(item) for item in value) + "]"
    if isinstance(value, (dict, frozendict)):
        for key in value:
            if not isinstance(key, str):
                raise ValueError(
                    f"a JSON column default's object keys are strings, not {key!r}"
                )
        return (
            "{"
            + ", ".join(
                f"{_json.dumps(key, ensure_ascii=False)}: {_jsonb_text(value[key])}"
                for key in sorted(value, key=_jsonb_key_order)
            )
            + "}"
        )
    raise ValueError(
        f"a JSON column cannot default to a {type(value).__name__}: {value!r}"
    )


def _json_default_to_sql(default_val: object, column_type: str) -> str | None:
    """The DEFAULT literal of a JSON/JSONB column: the default's JSON text, cast.

    The value a JSON column defaults to is a JSON document, whatever Python
    type spells it. The scalar rule quotes a str as SQL text and writes numbers
    and booleans bare, which is right for a text or numeric column and wrong
    for this one: ``DEFAULT ''`` is not JSON at all (PostgreSQL refuses the
    CREATE TABLE), ``DEFAULT 'done'`` likewise, ``DEFAULT '12'`` is the NUMBER
    12 where the str "12" was declared, and ``DEFAULT 0`` is an integer
    expression a jsonb column will not take. The literal here is the JSON text
    of the declared value — ``'""'::jsonb`` for the empty string — which is
    also what the ORM's JSON writer binds when that value is saved, so a row
    that took the default and a row that was given it hold the same document.
    """
    if type(default_val).__name__ == "object" or default_val is None:
        return None
    if callable(default_val):
        # A factory (``default=dict``) builds a fresh value per instance on
        # the Python side; it is not a literal, so the column has no DEFAULT
        # — as the scalar rule has always answered for it.
        return None
    text = _jsonb_text(default_val).replace("'", "''")
    return f"'{text}'::{column_type.strip().lower()}"


def _db_default_to_sql(db_default_val) -> str | None:
    """Convert a ``Field(db_default=...)`` value to a SQL DEFAULT expression.

    Two shapes are accepted:
      - ``DatabaseDefault("<raw sql>")`` → the wrapped SQL emitted verbatim
        (e.g. ``gen_random_uuid()``, ``now()``).
      - A Python literal (``0``, ``"active"``, ``True``, ...) → safely
        SQL-quoted/escaped via ``_python_default_to_sql`` (strings quoted,
        ints/floats/bools as SQL literals).

    Returns None when the value carries no usable default.
    """
    if db_default_val is None:
        return None
    if isinstance(db_default_val, DatabaseDefault):
        return db_default_val.sql
    return _python_default_to_sql(db_default_val)


def _column_default_sql(field_obj: object, column_type: str) -> str | None:
    """The SQL DEFAULT clause value for a model's class attribute, or None.

    A field carries its default in one of two shapes. Declared through
    ``Field(...)`` the class attribute is a ``FieldInfo`` holding ``db_default``
    (a database-side expression) and ``default`` (a Python literal). Declared
    BARE — ``count: int = 0``, ``status: Status = Status.DRAFT`` — the class
    attribute IS the default value. Both must produce a DEFAULT clause, and a
    bare value must never be asked for attributes only ``FieldInfo`` has.

    ``column_type`` is the column's SQL type as the CREATE TABLE spells it. A
    Python literal defaulting a JSON/JSONB column is rendered as its JSON text
    (``_json_default_to_sql``); every other column takes the scalar literal.
    A ``DatabaseDefault`` is an expression the declaration wrote itself and is
    emitted as written, whatever the column.
    """
    if field_obj is None:
        return None
    is_json = column_type.strip().upper() in _JSON_COLUMN_TYPES
    if isinstance(field_obj, FieldInfo):
        if field_obj.db_default is not None:
            if is_json and not isinstance(field_obj.db_default, DatabaseDefault):
                return _json_default_to_sql(field_obj.db_default, column_type)
            return _db_default_to_sql(field_obj.db_default)
        default_val = field_obj.default
    else:
        default_val = field_obj
    if is_json:
        return _json_default_to_sql(default_val, column_type)
    return _python_default_to_sql(default_val)


def _declared_columns(model_cls) -> dict[str, object]:
    """Every column DECLARATION visible on ``model_cls``, resolved down the MRO.

    A column's declaration is the class attribute a field name is bound to:
    usually a ``FieldInfo`` from ``Field(...)``, sometimes a bare default value.
    Everything the DDL generator needs beyond the annotation is on it — the
    DEFAULT, ``db_type``, a vector's dimensions and index options, a custom
    field's own column type.

    An abstract parent contributes its FIELDS to a concrete subclass, so it must
    contribute their declarations too: reading only ``model_cls.__dict__`` gave
    a mixin's column its type (the annotation walk below already went down the
    MRO) and nothing else, which is how a NOT NULL column with no DEFAULT — one
    no INSERT can omit — reached several shipped tables. Nearest class last, so
    a concrete model redeclaring a mixin's column still wins.
    """
    declared: dict[str, object] = {}
    for klass in reversed(model_cls.__mro__):
        declared.update(vars(klass))
    return declared


def _declared_column(model_cls, field_name: str) -> object:
    """One column's declaration, resolved the way :func:`_declared_columns` is."""
    return _declared_columns(model_cls).get(field_name)


def _column_admits_null(
    field_meta: FieldMeta, annotation: TypeForm[object], declaration: object
) -> bool:
    """Whether the DDL leaves a column nullable: the one NOT NULL rule.

    A key or an auto column is never NULL; any other column is NOT NULL unless
    its annotation admits None or its declared default is None.
    """
    if field_meta.primary_key or field_meta.auto:
        return False
    return _annotation_is_nullable(annotation) or (
        isinstance(declaration, FieldInfo) and declaration.default is None
    )


def _nullable_columns(model_cls) -> frozenset[str]:
    """The table's columns that admit NULL: its own nullable fields, and every
    single-table-inheritance child's column (a sibling's row leaves it NULL)."""
    meta = model_cls._meta
    annotations = declared_annotations(model_cls)
    declarations = _declared_columns(model_cls)
    own = {
        name
        for name, field_meta in meta.fields.items()
        if _column_admits_null(
            field_meta, annotations.get(name), declarations.get(name)
        )
    }
    return frozenset((*own, *meta.sti_child_fields))


def _field_to_sql_type(model_cls, field_name: str) -> str:
    """Map a model field to its PostgreSQL column type using annotations.

    An annotation's type is read through ``pgtypes.COLUMN_TYPES_BY_NAME``, the
    one Python-type → PostgreSQL-type table.
    """
    field_obj = _declared_column(model_cls, field_name)
    # A class attribute for this field is a FieldInfo only when declared via
    # Field()/VectorField()/create_field(); a plain default value or an M2M
    # descriptor is not, and carries none of the db_type/vector/custom metadata.
    if isinstance(field_obj, FieldInfo):
        # 1. An explicit ``Field(db_type="BIGINT")`` override wins — for columns the
        #    annotation cannot express (e.g. a 64-bit BIGINT, which the int→INTEGER
        #    default would silently narrow to 32-bit).
        explicit = field_obj.db_type
        if explicit:
            return explicit
        # 2. VectorField sets vector_dimensions; regular FieldInfo does not.
        vdim = field_obj.vector_dimensions
        if vdim is not None:
            return f"vector({vdim})"

    # 3. A CustomField (EmailField/UUIDField/JSONField/…) declares its own
    #    db_type(). Which field applies to a column is resolved once, at class
    #    creation, onto _meta.custom_field_columns — and that is the mapping the
    #    write and hydration paths translate through. Reading the SAME mapping
    #    here is what makes the column's type and the form of the value stored
    #    in it one decision: a field reached by an annotated type rather than by
    #    create_field() cannot end up translating a column whose type was picked
    #    as though it were not there, or the reverse.
    #
    #    Outside the declaration gate above, because a registered default needs
    #    no FieldInfo at all — a bare ``amount: Money`` is a column too.
    custom = model_cls._meta.custom_field_columns.get(field_name)
    if custom is not None:
        return custom.db_type()

    # An enum column holds its members' values, in the values' own type. The
    # class resolved the annotation (string or not, optional or not) to its
    # enum when it was created.
    enum_cls = model_cls.__dhi_enum_coercers__.get(field_name)
    if enum_cls is not None:
        return enum_column_type(enum_cls)

    python_type = declared_annotations(model_cls).get(field_name, str)

    # Normalize the annotation to a COLUMN_TYPES_BY_NAME key. This deliberately handles the
    # three shapes the old ``.__name__`` path missed — all of which fell through to
    # TEXT: a PEP 604 ``int | None`` union (no ``__origin__``), a ``typing.Union`` /
    # ``Optional`` form, and — crucially — a PEP 563 STRING annotation, since
    # ``from __future__ import annotations`` turns EVERY annotation into a string
    # (``"int | None"``, ``"datetime | None"``, ``"dict[str, int]"``). Without this a
    # model that uses future-annotations + optional columns produces a schema that
    # disagrees with its hand-written migrations.
    type_name = _annotation_pg_key(python_type)

    pg_type = COLUMN_TYPES_BY_NAME.get(type_name)
    if pg_type is not None:
        # Decimal precision/scale → NUMERIC(p, s) so a
        # Decimal(max_digits=10, decimal_places=2) column keeps its constraint
        # instead of collapsing to an unconstrained NUMERIC (and matches the
        # migrations.py ModelExtractor generator exactly).
        if (
            pg_type == "NUMERIC"
            and isinstance(field_obj, FieldInfo)
            and field_obj.max_digits is not None
        ):
            if field_obj.decimal_places:
                return f"NUMERIC({field_obj.max_digits}, {field_obj.decimal_places})"
            return f"NUMERIC({field_obj.max_digits})"
        return pg_type

    return "TEXT"


def _annotation_pg_key(annotation) -> str:
    """Best-effort ``COLUMN_TYPES_BY_NAME`` lookup key for a field annotation.

    Resolves a real PEP 604 / ``typing`` union to its first non-None member, a
    generic alias (``dict[str, int]``) to its origin name, and a PEP 563 STRING
    annotation (``"datetime | None"``, ``"Optional[int]"``, ``"dict[str, int]"``,
    ``"uuid.UUID | None"``) to the bare base type name. Returns ``str(annotation)``
    verbatim if it cannot do better (so the caller still maps it / falls back to TEXT).
    """
    # Real union — PEP 604 ``X | None`` (types.UnionType) OR typing.Union / Optional —
    # unwrap to the first non-None member. (A generic alias like dict[str,int] also has
    # __args__, so guard on union-ness, not on the mere presence of __args__.)
    # dynamic-attr: introspecting a typing construct — ``__origin__`` exists only on generic aliases / Union forms, not on plain type annotations
    origin = getattr(annotation, "__origin__", None)
    is_union = origin is typing.Union or isinstance(annotation, types.UnionType)
    if is_union:
        non_none = [
            a
            # dynamic-attr: reading a Union's ``__args__`` members — present only on typing/Union constructs
            for a in getattr(annotation, "__args__", ())
            if a is not type(None)
        ]
        if non_none:
            annotation = non_none[0]
            # dynamic-attr: introspecting the unwrapped member's ``__origin__`` — present only if it is itself a generic alias
            origin = getattr(annotation, "__origin__", None)

    if isinstance(annotation, type):
        return annotation.__name__
    if origin is not None and isinstance(origin, type):
        # Generic alias such as dict[str, int] → "dict", list[int] → "list".
        return origin.__name__

    # PEP 563 string annotation (or any other str-able form).
    text = str(annotation).strip()
    for prefix in ("typing.Optional[", "Optional[", "typing.Union[", "Union["):
        if text.startswith(prefix) and text.endswith("]"):
            text = text[len(prefix) : -1]
            break
    if "|" in text:  # PEP 604 "A | None" → first non-None alternative
        for part in text.split("|"):
            part = part.strip()
            if part and part not in ("None", "NoneType"):
                text = part
                break
    if "[" in text:  # drop generic params: "dict[str, int]" → "dict"
        text = text.split("[", 1)[0].strip()
    text = text.strip("'\"")  # drop a quoted forward ref
    if "." in text:  # module qualifier: "datetime.datetime" → "datetime"
        text = text.rsplit(".", 1)[1]
    return text


def _auto_pk_sql_type(field_obj) -> str:
    """SQL type for an ``auto=True`` primary key.

    Default is ``SERIAL`` (int32 identity). Opt into a 64-bit identity column with
    ``Field(primary_key=True, auto=True, big=True)`` → ``BIGSERIAL`` (or an explicit
    ``db_type="BIGSERIAL"`` / ``"BIGINT"``). High-volume append/cursor tables whose row
    count can exceed ~2.1B (the int32 SERIAL ceiling) should set ``big=True``. Additive:
    a plain auto PK is byte-for-byte unchanged (``SERIAL``).
    """
    if isinstance(field_obj, FieldInfo):
        explicit = field_obj.db_type
        if explicit:
            # An explicit BIGINT/BIGSERIAL override on an auto PK means BIGSERIAL.
            up = explicit.strip().upper()
            return "BIGSERIAL" if up in ("BIGINT", "BIGSERIAL") else explicit
        if field_obj.big:
            return "BIGSERIAL"
    return "SERIAL"


def row_id_ceiling(model_cls: type) -> int:
    """The largest id ``model_cls``'s primary key column holds.

    The bound a request-supplied id naming a row of this table (or a foreign
    key into it, whose column follows the key's type) is checked against:
    ``bounded_row_id(raw, name=..., hi=row_id_ceiling(Book))``, or
    ``Field(le=row_id_ceiling(Book))`` on a body or query model. Read from the
    column's own type, the one ``hyper setup`` declares — ``SERIAL`` (the
    default auto key) holds 2**31 - 1, ``big=True`` / ``BIGSERIAL`` 2**63 - 1 —
    because a larger value names no row and, bound against the column, is the
    server's "out of range" error rather than a miss.

    Raises:
        TypeError: the table has a composite key, or a key that is not an
            integer column: no single number names its rows.
    """
    meta = model_cls._meta
    if meta.is_composite_pk:
        raise TypeError(
            f"{model_cls.__name__} has a composite primary key; no single id "
            "names its rows"
        )
    key = meta.pk_field
    if meta.fields[key].auto:
        column_type = _auto_pk_sql_type(_declared_column(model_cls, key))
    else:
        column_type = _field_to_sql_type(model_cls, key)
    integer_range = INTEGER_COLUMN_RANGES.get(column_type.strip().upper())
    if integer_range is None:
        raise TypeError(
            f"{model_cls.__name__}.{key} is a {column_type} column, not an "
            "integer one; its rows are not named by a number"
        )
    return integer_range[1]


class ForeignKeyTargetError(TypeError):
    """A foreign key whose referenced column cannot be named: its target
    model's primary key is composite, and the declaration did not say which
    (unique) column it references."""


def foreign_key_target(foreign_key: str) -> tuple[str, str]:
    """The table and column a declared ``foreign_key`` references — the one
    answer for ``hyper setup``'s CREATE TABLE, the migration extractor and the
    schema repair.

    ``"table.column"`` names its column. A bare table names its model's
    primary key, whatever it is called (``hyper_sessions`` is keyed by
    ``session_id``, not ``id``); a model keyed by several columns has no one
    column to reference, so that declaration is refused by name
    (:class:`ForeignKeyTargetError`) — it must name the unique column it
    means. A table no model in this process declares has no model to say
    otherwise; its key is the platform's default primary key, ``id``.
    """
    if "." in foreign_key:
        table, column = foreign_key.rsplit(".", 1)
        return table, column
    target = _model_registry.get(foreign_key)
    if target is None:
        return foreign_key, "id"
    tmeta = target._meta
    if tmeta.is_composite_pk:
        raise ForeignKeyTargetError(
            f"foreign_key={foreign_key!r} references {target.__name__}, whose "
            f"primary key is composite ({', '.join(tmeta.pk_fields)}): a "
            f"single-column foreign key cannot reference it; name the unique "
            f"column it means (foreign_key='{foreign_key}.<column>')"
        )
    return foreign_key, tmeta.pk_field


def _fk_column_sql_type(fk_target: str, field_obj) -> str:
    """SQL column type for a ``foreign_key`` column.

    Derives the type from the TARGET model's primary key so a FK to a TEXT/UUID/BIGINT
    PK gets a *compatible* column type instead of a hardcoded ``INTEGER`` (which silently
    breaks against a non-int PK). Resolution order:

    1. An explicit ``db_type`` / ``big=True`` on the FK field wins (caller-stated intent).
    2. Otherwise resolve the target table → model in the registry and map its PK type:
       a SERIAL/BIGSERIAL auto PK becomes the matching INTEGER/BIGINT FK column, any other
       PK type (TEXT, UUID, …) is used verbatim.
    3. Fall back to ``INTEGER`` when the target is unresolvable, so an INTEGER-PK
       target yields an INTEGER FK column.
    """
    if isinstance(field_obj, FieldInfo):
        explicit = field_obj.db_type
        if explicit:
            return explicit
        if field_obj.big:
            return "BIGINT"

    # fk_target is a table name, optionally "table.column".
    target_table, _, named_column = fk_target.partition(".")
    target_cls = _model_registry.get(target_table)
    # _model_registry only ever holds concrete Model classes, each registered by
    # ModelMeta.__new__ *after* it assigns ``_meta`` — so a non-None entry always
    # carries a TableMeta.
    if target_cls is not None:
        tmeta = target_cls._meta
        # The referenced column: the one named, else the single primary key
        # (a composite-PK target names no column; INTEGER fallback, and the
        # REFERENCES clause refuses it — foreign_key_target).
        if named_column:
            column = named_column if named_column in tmeta.fields else ""
        else:
            pk_names = tmeta.pk_fields
            column = pk_names[0] if len(pk_names) == 1 else ""
        if column:
            col_meta = tmeta.fields[column]
            if col_meta.auto:
                # SERIAL/BIGSERIAL target → INTEGER/BIGINT FK column.
                pk_type = _auto_pk_sql_type(target_cls.__dict__.get(column))
                return "BIGINT" if pk_type == "BIGSERIAL" else "INTEGER"
            return _field_to_sql_type(target_cls, column)
    return "INTEGER"


def change_token_ddl(table: str, column: str) -> list[str]:
    """Idempotent database-owned change-token DDL for ``table.column``.

    Every insert/update replaces the token, including SQL and bulk writers. Tokens
    participate in the writer transaction; deletes followed by inserts get a new
    incarnation. This is a freshness marker, not an ordered revision or credential.
    ``makemigrations`` emits the same trigger for a model declaring
    ``Meta.change_token`` (see :func:`model_triggers`).
    """
    return [change_token_trigger(table, column).create_sql()]


def model_triggers(model_cls) -> tuple[TableTrigger, ...]:
    """The row triggers the model's ``Meta`` declares on its table.

    ``Meta.append_only``, ``Meta.change_token`` and every ``Meta.counters``
    entry, in that order. The one source ``generate_ddl_for_model``, the
    migration diff and the schema repair take them from. A change token that
    does not name a non-null, non-key TEXT column with ``editable=False`` is
    refused here, naming the rule.
    """
    meta = model_cls._meta
    table = meta.table
    triggers: list[TableTrigger] = []
    if meta.append_only:
        triggers.append(append_only_trigger(table, expired=delete_passage(table)))
    if meta.change_token is not None:
        token = meta.change_token
        if token not in meta.fields:
            raise ValueError("Meta.change_token must name a declared field")
        token_meta = meta.fields[token]
        if (
            token_meta.primary_key
            or token_meta.auto
            or token_meta.editable
            or _field_to_sql_type(model_cls, token) != "TEXT"
            or _annotation_is_nullable(declared_annotations(model_cls).get(token))
            or model_cls.__dict__[token].default is None
        ):
            raise ValueError(
                "Meta.change_token requires a non-null, non-PK TEXT field with editable=False"
            )
        triggers.append(change_token_trigger(table, token))
    if meta.column_freeze is not None:
        triggers.append(
            immutable_columns_trigger(
                table, meta.column_freeze, (*meta.fields, *meta.sti_child_fields)
            )
        )
    if meta.balanced_by is not None:
        triggers.extend(journal_triggers(table, meta.balanced_by))
    triggers.extend(counter_triggers(model_cls))
    triggers.extend(balance_triggers(model_cls, _field_to_sql_type))
    return tuple(triggers)


def _compile_declared_checks(
    model_cls,
) -> tuple[CompiledCheck | CompiledExclude, ...]:
    """The table's declared constraints compiled against its columns.

    Declared means ``Meta.constraints`` plus what the model's mixins derive
    through :meth:`Model._derived_constraints` — an interval ledger's
    exclusion, whose columns and table are only known on the concrete class.

    Columns are the table's own plus, on a single-table hierarchy's owner,
    every descendant's. Two declarations with one name are refused: PostgreSQL
    keeps one constraint per name per table, so the second would either fail
    the CREATE or silently never exist.
    """
    meta = model_cls._meta
    columns = frozenset(meta.fields) | frozenset(meta.sti_child_fields)
    compiled: list[CompiledCheck | CompiledExclude] = []
    seen: set[str] = set()
    for constraint in (*meta.constraints, *model_cls._derived_constraints()):
        if isinstance(constraint, Exclude):
            built: CompiledCheck | CompiledExclude = compile_exclude(
                constraint, meta.table, columns, tuple(meta.pk_fields)
            )
        else:
            built = compile_check(constraint, meta.table, columns)
        if built.name in seen:
            raise ConstraintDefinitionError(
                f"table {meta.table!r} declares constraint {built.name!r} twice"
            )
        seen.add(built.name)
        compiled.append(built)
    return tuple(compiled)


def _holds_text(annotation: TypeForm[object]) -> bool:
    """Whether a field's (Annotated-stripped) type is ``str`` or ``str | None``."""
    if annotation is str:
        return True
    if typing.get_origin(annotation) in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(annotation) if a is not type(None)]
        return members == [str]
    return False


def _field_bounds_check(owner, table: str, name: str) -> CompiledCheck | None:
    """The derived CHECK for one column's declared ``Field(...)`` bounds.

    The bounds are read through ``fold_constraints`` — the same reading the
    field's validator was compiled from — so the table and the validator
    cannot hold different numbers.
    """
    field_data = owner.__dhi_fields__.get(name)
    if field_data is None:
        return None
    folded = fold_constraints(field_data["constraints"], owner.model_config)
    if (
        folded.gt is None
        and folded.ge is None
        and folded.lt is None
        and folded.le is None
        and folded.min_length is None
        and folded.max_length is None
    ):
        return None
    return field_bounds_check(
        table,
        name,
        _field_to_sql_type(owner, name),
        is_text=_holds_text(field_data["base_type"]),
        gt=folded.gt,
        ge=folded.ge,
        lt=folded.lt,
        le=folded.le,
        min_length=folded.min_length,
        max_length=folded.max_length,
        allow_inf_nan=folded.allow_inf_nan,
    )


def acyclic_guard(model_cls) -> AcyclicGuard | None:
    """The hierarchy guard ``Meta.acyclic_parent`` gives the model's table, or None.

    Validated here — at class creation, and again wherever DDL or a migration
    diff is produced: the parent must be a column other than the key, the key
    (the primary key unless named) must be the primary key or a unique column,
    and a foreign key on the parent must point back at this table's key. Any
    other shape is not a parent hierarchy the guard's walk can follow.
    """
    meta = model_cls._meta
    spec = meta.acyclic_parent
    if spec is None or not meta.table:
        return None
    where = f"{model_cls.__name__}.Meta.acyclic_parent"
    if spec.key is None and meta.is_composite_pk:
        raise ValueError(
            f"{where}: table {meta.table!r} has a composite primary key; name "
            f"the unique column a parent is named by with AcyclicParent(key=...)"
        )
    key = meta.pk_field if spec.key is None else spec.key
    for column in (spec.parent, key):
        if column not in meta.fields:
            raise ValueError(f"{where}: {column!r} is not a column of {meta.table!r}")
    if spec.parent == key:
        raise ValueError(f"{where}: the parent column cannot be the key {key!r}")
    key_meta = meta.fields[key]
    parent_meta = meta.fields[spec.parent]
    if not (key_meta.primary_key or key_meta.unique):
        raise ValueError(
            f"{where}: key {key!r} names no single row — it must be the primary "
            f"key or unique"
        )
    if parent_meta.primary_key:
        raise ValueError(f"{where}: the parent column cannot be a primary key")
    if parent_meta.foreign_key is not None:
        target_table, _, target_column = parent_meta.foreign_key.partition(".")
        if target_table != meta.table or target_column not in ("", key):
            raise ValueError(
                f"{where}: {spec.parent!r} references {parent_meta.foreign_key!r}, "
                f"not {meta.table}.{key}"
            )
    if key_meta.auto:
        # The identity's underlying integer type: the walk's cursor holds a
        # key value, it does not own a sequence.
        identity = _auto_pk_sql_type(_declared_column(model_cls, key))
        key_type = {"SERIAL": "INTEGER", "BIGSERIAL": "BIGINT"}.get(identity, identity)
    else:
        key_type = _field_to_sql_type(model_cls, key)
    return AcyclicGuard(
        table=meta.table,
        parent=spec.parent,
        key=key,
        key_type=key_type,
        check=acyclic_parent_check(meta.table, spec.parent, key),
    )


def model_check_constraints(
    model_cls,
) -> tuple[CompiledCheck | CompiledExclude, ...]:
    """Every CHECK and EXCLUDE constraint the model's table carries.

    Declared: ``Meta.constraints`` and the exclusions the model's mixins derive
    (:meth:`Model._derived_constraints`). Derived: the no-self-parent check of a
    ``Meta.acyclic_parent`` hierarchy (:func:`acyclic_guard`), one per column annotated with an
    ``enum.Enum`` whose column type holds the enum's values as text or
    integers (see :func:`hyperdjango.constraints.enum_check`), and one per
    column whose ``Field(...)`` declares a numeric bound or a text length
    (:func:`hyperdjango.constraints.field_bounds_check`) — the column's own
    and, on a single-table hierarchy's owner, every descendant's. A foreign
    key, an auto column, and a column a custom field owns, get no derived
    check: the referenced key, the sequence, or the field's own type decides
    what they hold.

    The one source both ``generate_ddl_for_model`` and the migration
    extractor read, so the CREATE TABLE and the diff agree on every check.
    """
    meta = model_cls._meta
    checks = list(_compile_declared_checks(model_cls))
    guard = acyclic_guard(model_cls)
    if guard is not None:
        checks.append(guard.check)
    columns: list[tuple[type, str, FieldMeta]] = [
        (model_cls, name, fmeta) for name, fmeta in meta.fields.items()
    ]
    columns.extend(
        (child_cls, name, fmeta)
        for name, (child_cls, fmeta) in meta.sti_child_fields.items()
    )
    for owner, name, fmeta in columns:
        if fmeta.foreign_key or fmeta.auto:
            continue
        if name in owner._meta.custom_field_columns:
            continue
        enum_cls = owner.__dhi_enum_coercers__.get(name)
        if enum_cls is not None:
            derived = enum_check(
                meta.table, name, enum_cls, _field_to_sql_type(owner, name)
            )
        else:
            derived = _field_bounds_check(owner, meta.table, name)
        if derived is not None:
            checks.append(derived)
    names = [c.name for c in checks]
    if len(names) != len(set(names)):
        raise ConstraintDefinitionError(
            f"table {meta.table!r} has two CHECK constraints named "
            f"{sorted({n for n in names if names.count(n) > 1})}"
        )
    return tuple(checks)


def model_required_extensions(model_cls) -> tuple[str, ...]:
    """The PostgreSQL extensions the model's table constraints need installed.

    Today that is ``btree_gist`` for an exclusion constraint that compares a
    plain column with ``=`` under GiST, and ``pg_trgm`` for a ``Meta.search``
    with a trigram part (its indexes use ``gin_trgm_ops``). Read by ``hyper
    setup``'s extension detection and emitted by :func:`generate_ddl_for_model`
    ahead of the CREATE TABLE, so a table that needs one is never created
    without it.
    """
    needed: list[str] = []
    for constraint in model_check_constraints(model_cls):
        if isinstance(constraint, CompiledExclude):
            needed.extend(e for e in constraint.extensions if e not in needed)
    search = model_cls._meta.search
    if search is not None and search.trigram and "pg_trgm" not in needed:
        needed.append("pg_trgm")
    return tuple(needed)


async def create_extension(db, name: str) -> None:
    """``CREATE EXTENSION IF NOT EXISTS`` into the search path's last schema.

    The extension goes where every session of a shared database can see it
    (see :mod:`hyperdjango.extension_ddl`): the last ordinary schema of this
    session's path, ``public`` on an ordinary database. Installed bare, it
    would land in the FIRST schema of the path — the one private to whichever
    session asked first — and be invisible to, then dropped from under, every
    other.

    The statement stays a plain ``CREATE EXTENSION`` (the schema is asked for
    first) so the driver still re-registers the vector and hstore type OIDs the
    moment one of those is installed.

    IF NOT EXISTS reads the catalog before it inserts, so two sessions
    creating the same extension at once both pass the check, and the one
    that commits second trips the catalog's unique index — ``hyper setup``
    run by several processes against one fresh database failed that way on
    everything but the first. That failure means the extension is there,
    which is exactly what was asked, and it is the only one taken as
    success; any other refusal propagates.
    """
    schema = await db.query_val(EXTENSION_SCHEMA_SQL)
    try:
        await db.execute(create_extension_statement(name, schema))
    except DatabaseError as exc:
        if not is_already_exists(exc):
            raise


@dataclass(frozen=True, slots=True)
class ModelDdl:
    """One statement of a model's DDL, and the index it creates, if any.

    ``index`` is the name the relation will have in the catalog (folded to
    lower case and cut to 63 bytes, as PostgreSQL does with an unquoted
    identifier), so a caller can ask whether it is already there without
    running the statement: ``CREATE INDEX IF NOT EXISTS`` locks the table
    before it looks.
    """

    sql: str
    index: str | None = None


def _catalog_name(identifier: str) -> str:
    """How PostgreSQL stores an unquoted identifier: lower case, 63 bytes."""
    return identifier.lower().encode()[:63].decode(errors="ignore")


def model_comments(model_cls) -> TableComments | None:
    """Every comment the model declares for its table — ``Meta.comment`` and
    each column's ``Field(description=...)``, a single-table hierarchy's child
    columns included — or None when it declares none."""
    meta = model_cls._meta
    columns: dict[str, str] = {
        name: fmeta.comment
        for name, fmeta in meta.fields.items()
        if fmeta.comment is not None
    }
    columns.update(
        (name, fmeta.comment)
        for name, (_, fmeta) in meta.sti_child_fields.items()
        if fmeta.comment is not None
    )
    if meta.comment is None and not columns:
        return None
    return TableComments(
        table=meta.table,
        table_comment=meta.comment,
        column_comments=frozendict(columns),
    )


def generate_ddl_for_model(model_cls) -> list[str]:
    """Generate DDL SQL statements for a Model class.

    Returns a list of SQL strings: the block installing any extension the
    table's constraints need into the search path's last schema (see
    :mod:`hyperdjango.extension_ddl`), the CREATE TABLE statement,
    then any CREATE INDEX statements. This is the single source of truth
    for table schema — ``hyper setup``, ``create_table_for_model()``,
    and test scripts all use this.

    Pure function — no DB access, no side effects.
    """
    return [statement.sql for statement in model_ddl(model_cls)]


def model_ddl(model_cls) -> list[ModelDdl]:
    """:func:`generate_ddl_for_model`, with each index statement's index named."""
    meta = model_cls._meta
    table = meta.table
    if not table:
        raise ValueError(f"Model {model_cls.__name__} has no Meta.table")
    partition_clause, partition_statements = hash_partition_ddl(meta)

    statements: list[str] = [
        install_extension_ddl(extension)
        for extension in model_required_extensions(model_cls)
    ]

    columns: list[str] = []
    scoped_keys: list[str] = []
    annotations = declared_annotations(model_cls)
    # Declarations resolved the same way the annotations just were, so a column
    # an abstract parent contributes arrives with its default and its db_type
    # and not only with its type.
    declarations = _declared_columns(model_cls)

    for field_name, field_meta in meta.fields.items():
        field_obj = declarations.get(field_name)
        if field_meta.foreign_key:
            # FK column type is derived from the TARGET model's PK type so a TEXT/UUID/BIGINT
            # PK gets a compatible FK column (not a hardcoded INTEGER). Falls back to INTEGER
            # (or BIGINT when the FK itself is declared big=True) when the target is
            # unresolvable.
            col_type = _fk_column_sql_type(field_meta.foreign_key, field_obj)
        elif field_meta.primary_key and field_meta.auto:
            # Auto-increment PK → SERIAL (int32) by default; big=True (or an explicit
            # db_type) opts into BIGSERIAL (int64) for high-volume cursor/append tables.
            col_type = _auto_pk_sql_type(field_obj)
        else:
            col_type = _field_to_sql_type(model_cls, field_name)

        parts = [f"    {qi(field_name)} {col_type}"]
        if field_meta.primary_key and not meta.is_composite_pk:
            parts.append("PRIMARY KEY")

        # NOT NULL: inferred from type annotation — non-optional, non-PK, non-auto
        # fields without a None default are NOT NULL.
        if (
            not field_meta.primary_key
            and not field_meta.auto
            and not _column_admits_null(
                field_meta, annotations.get(field_name), field_obj
            )
        ):
            parts.append("NOT NULL")

        if field_meta.unique:
            parts.append("UNIQUE")

        # DEFAULT clause — emitted for ANY column (including primary keys) that
        # carries a db_default or a Python literal default. A primary key with
        # a db_default (e.g. a UUID PK defaulting to gen_random_uuid()) gets its
        # DEFAULT just like any other column; SERIAL auto PKs supply their own.
        if not field_meta.auto:
            default_sql = _column_default_sql(field_obj, col_type)
            if default_sql is not None:
                parts.append(f"DEFAULT {default_sql}")

        scope = (
            foreign_key_scope(model_cls, field_name) if field_meta.foreign_key else None
        )
        if field_meta.foreign_key and scope is None:
            # The target's real key column (foreign_key_target): the one the
            # migration extractor names too, so the two never disagree.
            tbl, col = foreign_key_target(field_meta.foreign_key)
            fk_clause = f"REFERENCES {qi(tbl)}({qi(col)})"
            if field_meta.on_delete:
                fk_clause += f" ON DELETE {field_meta.on_delete}"
            parts.append(fk_clause)
        elif scope is not None:
            # Keyed with the row scope: a table-level clause, below.
            scoped_keys.append(
                foreign_key_clause(
                    (scope, field_name),
                    field_meta.foreign_key,
                    (scope, foreign_key_target(field_meta.foreign_key)[1]),
                    field_meta.on_delete,
                    (field_name,),
                )
            )

        columns.append(" ".join(parts))

    # STI child fields (nullable columns for child-specific data)
    for field_name, entry in meta.sti_child_fields.items():
        child_cls, field_meta = entry
        field_obj = _declared_column(child_cls, field_name)
        col_type = _sti_child_column_sql_type(child_cls, field_name, field_meta)
        parts = [f"    {qi(field_name)} {col_type}"]
        default_sql = _column_default_sql(field_obj, col_type)
        if default_sql is not None:
            parts.append(f"DEFAULT {default_sql}")
        columns.append(" ".join(parts))

    if meta.is_composite_pk:
        pk_cols = ", ".join(qi(c) for c in meta.pk_fields)
        columns.append(f"    PRIMARY KEY ({pk_cols})")

    # Composite UNIQUE constraints: Meta.unique_together and each Unique in
    # Meta.constraints, NULLS NOT DISTINCT where it was declared so.
    for ut in meta.unique_together:
        columns.append(
            f"    {unique_clause(ut, nulls_distinct=ut not in meta.nulls_not_distinct)}"
        )

    # CHECK constraints — Meta.constraints and the enum-derived ones. The
    # table is new, so every check is created valid; ``validate=False`` only
    # matters when a check is added to a table that already holds rows.
    for check in model_check_constraints(model_cls):
        columns.append(f"    {check.clause()}")

    # Foreign keys keyed with the row scope (foreign_key_scope), after the
    # UNIQUE (tenant_id, id) a self-reference needs.
    columns.extend(f"    {clause}" for clause in scoped_keys)

    unlogged = "UNLOGGED " if meta.unlogged else ""
    create_sql = f"CREATE {unlogged}TABLE IF NOT EXISTS {qi(table)} (\n"
    create_sql += ",\n".join(columns)
    create_sql += "\n)" + partition_clause
    if meta.storage is not None:
        create_sql += meta.storage.with_clause()
    statements.append(create_sql)
    if meta.unlogged:
        # The table's own sequences are LOGGED, so its ids survive a standby's
        # promotion (hyperdjango.unlogged_sequences says why).
        statements.append(logged_sequences_sql(table))

    # Meta.append_only, Meta.change_token and Meta.counters: the row triggers
    # the model declares. Each statement reads the catalog first and creates
    # only what is missing, so re-running setup is a no-op that takes no lock
    # on a live table (see hyperdjango.table_triggers).
    statements.extend(trigger.create_sql() for trigger in model_triggers(model_cls))

    # Meta.comment and each Field(description=...): the table's documentation,
    # set only where the live comment differs (see hyperdjango.table_comments).
    comments = model_comments(model_cls)
    if comments is not None:
        statements.append(comments.create_sql())

    # Meta.acyclic_parent: the trigger that refuses a parent cycle from any
    # writer. Its no-self-parent CHECK is already among the table's checks.
    guard = acyclic_guard(model_cls)
    if guard is not None:
        statements.append(guard.create_sql())

    # Index statements (including pgvector HNSW/IVFFlat), each recorded with
    # the index it creates.
    created_indexes: dict[int, str] = {}
    for field_name, field_meta in meta.fields.items():
        if field_meta.index and not field_meta.primary_key:
            idx_name = f"idx_{table}_{field_name}"
            field_obj = declarations.get(field_name)
            vdim = (
                field_obj.vector_dimensions
                if isinstance(field_obj, FieldInfo)
                else None
            )
            if vdim is not None:
                idx_type = field_obj.vector_index_type or "hnsw"
                idx_ops = field_obj.vector_index_ops or "vector_cosine_ops"
                idx_sql = (
                    f"CREATE INDEX IF NOT EXISTS {idx_name} ON {qi(table)} "
                    f"USING {idx_type} ({qi(field_name)} {idx_ops})"
                )
                idx_params = field_obj.vector_index_params
                if idx_params:
                    with_parts = ", ".join(f"{k} = {v}" for k, v in idx_params.items())
                    idx_sql += f" WITH ({with_parts})"
                statements.append(idx_sql)
            else:
                statements.append(
                    f"CREATE INDEX IF NOT EXISTS {idx_name} ON {qi(table)}({qi(field_name)})"
                )
            created_indexes[len(statements) - 1] = _catalog_name(idx_name)

    # Meta.indexes — composite, partial, GIN, expression, etc.
    for idx in meta.indexes:
        statements.append(_generate_index_ddl(table, idx))
        created_indexes[len(statements) - 1] = _catalog_name(
            _index_ddl_name(table, idx)
        )

    # Children inherit the complete parent index/trigger contract.
    statements.extend(partition_statements)
    return [
        ModelDdl(sql=sql, index=created_indexes.get(position))
        for position, sql in enumerate(statements)
    ]


async def create_table_for_model(model_cls, *, db=None, drop: bool = False) -> None:
    """Create a database table from a Model class definition.

    Generates DDL from the model's ``_meta`` via ``generate_ddl_for_model()``
    and executes it. The single source of truth for table schema.

    Args:
        model_cls: The Model class to create a table for.
        db: Database instance. Uses ``get_db()`` if not provided.
        drop: If True, drops the table first (CASCADE).
    """
    if db is None:
        db = get_db()

    if drop:
        await drop_table_for_model(model_cls, db=db)

    # Every statement waits at most SETUP_DDL_LOCK_TIMEOUT_MS for a lock, and
    # one that gives up names the backends holding the table (or a table its
    # foreign keys reference) — never an unbounded wait behind a writer that
    # left a transaction open.
    #
    # And a statement whose work is already done is not run at all. Every
    # statement but an index creation reads the catalog before it locks
    # anything (CREATE TABLE IF NOT EXISTS, the trigger and guard blocks); a
    # CREATE INDEX IF NOT EXISTS takes a SHARE lock on the table BEFORE it
    # looks for the index, so re-running setup on a live table used to queue
    # behind every open writer and then block every writer behind itself. The
    # indexes already in the catalog are read once, and their statements
    # skipped.
    statements = model_ddl(model_cls)
    scope = _lock_scope(model_cls)
    index_names = [s.index for s in statements if s.index is not None]
    present = (
        await _existing_relations(db, model_cls._meta.table, index_names)
        if index_names
        else frozenset()
    )
    todo = [s.sql for s in statements if s.index is None or s.index not in present]
    if not todo:
        return

    # The table's statements run as ONE transaction in one round trip (see
    # `execute_bounded_ddl_batch`): a model is a CREATE TABLE, its indexes and
    # its triggers, and paying a BEGIN, a SET, the statement and a COMMIT for
    # each one is what a busy host multiplied into minutes. When the batch
    # succeeds the table is complete. When it fails nothing of it took effect,
    # and the statements are run one at a time below — the path that knows
    # which statement a refusal belongs to and that a concurrent creator
    # already made one of them.
    try:
        await execute_bounded_ddl_batch(db, todo, scope)
        return
    except DatabaseError:
        pass
    except DdlLockTimeout as exc:
        exc.add_note(f"creating the table of {model_cls.__name__}")
        raise

    # A failed statement raises the typed hierarchy, and exactly ONE class of
    # failure is swallowed: the one that means "someone already did this"
    # (`is_already_exists` — the duplicate-object SQLSTATEs, plus the catalog
    # unique violation a losing concurrent CREATE ... IF NOT EXISTS trips). That
    # is what keeps model DDL idempotent under concurrency, and it is the only
    # outcome under which returning normally is true.
    #
    # EVERYTHING else propagates, carrying the refused statement as a note. A
    # ProgrammingError here is a syntax error or an undefined object, not a
    # re-run: the table, index or constraint the model declares does NOT exist
    # afterwards, and returning normally would tell `hyper setup` — and every
    # other caller — that a schema exists which was never created. A UNIQUE
    # index that silently is not there is duplicate rows in production.
    for sql in todo:
        try:
            await execute_bounded_ddl(db, sql, scope)
        except DatabaseError as exc:
            if is_already_exists(exc):
                continue
            exc.add_note(f"refused DDL statement for {model_cls.__name__}:\n{sql}")
            raise
        except DdlLockTimeout as exc:
            exc.add_note(f"creating the table of {model_cls.__name__}")
            raise


def model_schema_objects(models) -> SchemaObjects:
    """Every function, trigger and view the models declare, in creation
    order: functions, the triggers that run them, views (a view may call a
    function). Two declarations of one function or view name are refused: it
    is created in one schema under one name. A trigger name with a framework
    trigger's or hierarchy guard's shape is refused: those are the
    framework's to manage."""
    functions: dict[str, SqlFunction] = {}
    views: dict[str, SqlView] = {}
    triggers: dict[tuple[str, str], BoundTrigger] = {}
    trigger_tables: list[str] = []
    for model_cls in models:
        meta = model_cls._meta
        if meta.sql_triggers is not None and meta.table not in trigger_tables:
            trigger_tables.append(meta.table)
            for trigger in meta.sql_triggers:
                if is_framework_trigger_name(meta.table, trigger.name) or (
                    is_acyclic_guard_name(trigger.name)
                ):
                    raise TypeError(
                        f"trigger {trigger.name!r} on {meta.table!r} has the name "
                        f"shape of a framework trigger"
                    )
                triggers[(meta.table, trigger.name)] = BoundTrigger(
                    table=meta.table, trigger=trigger
                )
        for function in meta.functions:
            if function.name in functions and functions[function.name] != function:
                raise TypeError(
                    f"function {function.name!r} is declared twice, differently "
                    f"(again on {model_cls.__name__})"
                )
            functions[function.name] = function
        for view in meta.views:
            if view.name in views and views[view.name] != view:
                raise TypeError(
                    f"view {view.name!r} is declared twice, differently "
                    f"(again on {model_cls.__name__})"
                )
            views[view.name] = view
    return SchemaObjects(
        functions=tuple(functions.values()),
        triggers=tuple(triggers.values()),
        views=tuple(views.values()),
        trigger_tables=tuple(trigger_tables),
    )


async def stale_application_triggers(
    db, declared: SchemaObjects
) -> list[tuple[str, str]]:
    """``(table, trigger)`` for each live application trigger a table's model
    no longer declares: not internal, not the framework's, not a guard."""
    if not declared.trigger_tables:
        return []
    rows = await db.query(
        "SELECT c.relname AS table_name, t.tgname FROM pg_trigger t "
        "JOIN pg_class c ON c.oid = t.tgrelid "
        "WHERE c.relnamespace = current_schema()::regnamespace "
        "AND c.relname = ANY($1::text[]) AND NOT t.tgisinternal",
        list(declared.trigger_tables),
    )
    return [
        (row["table_name"], row["tgname"])
        for row in rows
        if row["tgname"] not in declared.declared_triggers(row["table_name"])
        and not is_framework_trigger_name(row["table_name"], row["tgname"])
        and not is_acyclic_guard_name(row["tgname"])
    ]


async def create_schema_objects(models, *, db=None) -> None:
    """Create the functions, triggers and views ``models`` declare, after
    their tables, and drop an application trigger a table's model no longer
    declares.

    Each statement reads the catalog and changes only what is not as
    declared, under the same bounded lock wait as a table's DDL. ``hyper
    setup`` calls it once every table exists.
    """
    if db is None:
        db = get_db()
    scope = [model_cls._meta.table for model_cls in models if model_cls._meta.table]
    declared = model_schema_objects(models)
    functions = [function.create_sql() for function in declared.functions]
    stale = [
        f"DROP TRIGGER IF EXISTS {qi(name)} ON {qi(table)}"
        for table, name in await stale_application_triggers(db, declared)
    ]
    rest = [
        *(bound.create_sql() for bound in declared.triggers),
        *(view.create_sql() for view in declared.views),
    ]
    for sql in (*functions, *stale, *rest):
        try:
            await execute_bounded_ddl(db, sql, scope)
        except DatabaseError as exc:
            exc.add_note(f"creating a declared function, trigger or view: {sql[:200]}")
            raise


def _lock_scope(model_cls) -> list[str]:
    """The tables a model's DDL locks: its own and those its foreign keys name."""
    meta = model_cls._meta
    tables = [meta.table]
    for field_meta in meta.fields.values():
        if field_meta.foreign_key:
            target = field_meta.foreign_key.partition(".")[0]
            if target not in tables:
                tables.append(target)
    return tables


_EXISTING_RELATIONS = (
    "SELECT c.relname FROM pg_catalog.pg_class c"
    " WHERE c.relname = ANY($2::text[]) AND c.relnamespace = coalesce("
    "(SELECT t.relnamespace FROM pg_catalog.pg_class t WHERE t.oid = to_regclass($1)),"
    " (SELECT n.oid FROM pg_catalog.pg_namespace n WHERE n.nspname = current_schema()))"
)


async def _existing_relations(db, table: str, names: list[str]) -> frozenset[str]:
    """Which of ``names`` already name a relation in ``table``'s schema.

    The test ``CREATE INDEX IF NOT EXISTS`` makes, asked of the catalog
    without locking the table: any relation of that name in the schema makes
    the statement a no-op. A table not created yet will be created in the
    current schema, so that is the schema asked about.
    """
    rows = await db.query_tuples(_EXISTING_RELATIONS, table, names)
    return frozenset(row[0] for row in rows)


async def drop_table_for_model(model_cls, *, db=None) -> None:
    """Drop a model's table (``DROP TABLE IF EXISTS ... CASCADE``).

    The DROP waits at most ``SETUP_DDL_LOCK_TIMEOUT_MS`` for the table and
    otherwise raises :class:`~hyperdjango.lockwait.DdlLockTimeout` naming the
    backends holding it.
    """
    if db is None:
        db = get_db()
    table = model_cls._meta.table
    await execute_bounded_ddl(
        db, f"DROP TABLE IF EXISTS {qi(table)} CASCADE", _lock_scope(model_cls)
    )


def drop_order(models: Sequence[type[Model]]) -> list[type[Model]]:
    """The order to drop ``models``' tables in: dependents before their targets.

    ``models`` is in creation order — every foreign-key target before the
    tables that reference it (``fixtures._sort_by_dependencies``) — and the
    drop order is its reverse, tableless models left out.

    It is the order that cannot deadlock against a writer. A writer inserting
    a row that references another table locks its own table first and the
    referenced one second, when the foreign-key check runs. Dropping the
    referenced table first takes it and then waits for the referencing table
    to drop the constraint — held by that writer, which is waiting for the
    referenced table: PostgreSQL breaks the cycle by failing one of them, and
    when it is the DROP, the table is not rebuilt. Dropped dependents-first,
    each DROP takes a referencing table first, waits there for the writer to
    finish, and the writer's check of the referenced table finds it free.
    """
    return [model for model in reversed(models) if model._meta.table]


# ── ORM query primitives (the one ORM import namespace) ──────────────────────
# F/Q/aggregates live in hyperdjango.expressions, but a query mixes them with
# Model/Field constantly, so they are also re-exported here. ORM code needs
# ONE import:
#     from hyperdjango.models import Model, Field, F, Q, Count, Sum
# (expressions.py has no back-edge to models, so this is cycle-free.)
# ── Exception → HTTP status (the one mapping authority) ──────────────────────
# A `.get()` miss escaping to the response boundary is a 404, not a 500.
# MultipleObjectsReturned is deliberately NOT a 404 — it is a data anomaly and
# maps to the generic 500 (registering it 404 would mask a real integrity bug).
from typing import TypeForm

from hyperdjango.exceptions import register_exception_status as _register_exc_status
from hyperdjango.expressions import (  # noqa: E402, F401  — intentional public re-export
    Avg,
    Case,
    Cast,
    Coalesce,
    Count,
    Exists,
    Expression,
    F,
    Greatest,
    Least,
    Max,
    Min,
    NotExists,
    OuterRef,
    Q,
    StdDev,
    Subquery,
    Sum,
    Value,
    Variance,
    When,
)

_register_exc_status(Model.DoesNotExist, 404)
