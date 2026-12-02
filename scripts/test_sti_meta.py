#!/usr/bin/env python3
# hyper-test: db_isolated
"""A single-table child's metadata is built like every other model's.

Run: uv run hyper-test sti_meta

What was wrong
--------------
The metaclass built each kind of model's ``TableMeta`` by hand, and the
single-table branch (and the proxy branch) computed less than the concrete
one. A child never got ``excluded_fields``, so ``to_dict()`` of a child
returned every ``Field(exclude=True)`` column of the root and of the child —
the shape of a password-hash leak through any endpoint that serialises a
child. It never got ``vector_columns``, so a VectorField on a child was sent to
PostgreSQL as an array literal pgvector refuses. It never got the table's
``database`` (a child of a routed model wrote to the default database),
``cache_ttl_seconds``, ``unique_together`` or ``indexes``, and a child's many-to-many
fields and foreign keys were never configured or handed to the query cache.

Three more defects sat beside it. A queryset mixin listed only on the child —
``class Sub(SoftDeleteMixin, Acct)`` — was ignored: the child's queryset was
composed from the parent's alone, so soft-deleted rows came back. The
class-creation check that refuses one column name declared as two types asked
the child's column type before the child had metadata, so a custom field's
``db_type()`` was looked up on the PARENT's ``custom_field_columns`` and the
column was judged by its annotation: two siblings declaring the same UUID
column were refused, and a VARCHAR(7) column slid past a TEXT one. And the
indexes a child declares — through an abstract mixin's ``Meta.indexes``, its
own ``Meta.indexes``, or ``index=True``/``unique=True`` on its own columns
(every VectorField asks for one) — were dropped: the shared table is created
from its owner, and nothing recorded them there.

What this proves
----------------
* ``to_dict()`` of a two- and three-level child, of a child with an excluded
  mixin column, and of a proxy omits every excluded field of every level;
* a VectorField on a child round-trips through ``save()`` and a read;
* the class of defect is gated, not only today's instances: ``TableMeta`` is
  constructed in exactly one place in ``models.py``, and that call names every
  init field of ``TableMeta``; every field is classified here, so a new one
  fails until it is; every registered model's derived sets equal an
  independent computation; a flat concrete model and an STI child with the
  same declarations agree on every derived field and hydration flag; a child
  and a proxy carry their owner's table options, the same objects;
* a child-only SoftDelete filters the child, composes before the parent's
  mixins and ahead of the discriminator, binds its successors on the composed
  class, and a mixin listed on both parent and child is composed once;
* two siblings declaring the same custom-field column are accepted, a custom
  column of a different ``db_type`` is refused;
* a child's mixin, ``Meta`` and column indexes are created on the shared table
  and ``makemigrations`` reads them, with nothing left to migrate; a clashing
  index name, a child re-routing its table and a child declaring its own
  search document are refused.

Reverting any one fix fails that fix's checks.

Measured peak RSS: 87 MB (run JSON ``peak_rss_mb``): the interpreter and the
native extension; a few dozen model classes and a handful of rows.
"""

import ast
import asyncio
import dataclasses
import enum
import inspect
from pathlib import Path

import hyperdjango.models as models_module
from hyperdjango.database import Database, set_db
from hyperdjango.db.pgzig_connection import DatabaseError
from hyperdjango.fields import ColorField, UUIDField, create_field
from hyperdjango.migrations import DatabaseIntrospector, ModelExtractor, SchemaDiffer
from hyperdjango.mixins import SoftDeleteMixin, SoftDeleteQuerySet, TimestampMixin
from hyperdjango.models import (
    Field,
    Index,
    Model,
    STIQuerySet,
    TableMeta,
    VectorField,
    _index_ddl_name,
    create_table_for_model,
    generate_ddl_for_model,
)
from hyperdjango.mrobind import successor_slot
from hyperdjango.postgres import SearchSpec
from hyperdjango.query import _model_registry
from hyperdjango.tenancy import TenantMixin, TenantQuerySet, tenant_context
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.validation.core import FieldInfo

DB_URL = isolated_database_url()


# ── Excluded fields at every level ───────────────────────────────────────


class HiddenMixin(Model):
    class Meta:
        abstract = True

    hidden: str = Field(default="", exclude=True)


class Acct(TimestampMixin):
    class Meta:
        table = "stimeta_accts"
        database = None
        cache_ttl_seconds = 45
        unique_together = [("name", "type")]

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="acct")
    name: str = Field(default="")
    secret: str = Field(default="", exclude=True)


class SubAcct(Acct):
    class Meta:
        sti = True
        sti_type = "sub"

    token: str = Field(default="", exclude=True)
    note: str = Field(default="")


class LeafAcct(SubAcct):
    class Meta:
        sti = True
        sti_type = "leaf"

    pin: str = Field(default="", exclude=True)
    label: str = Field(default="")


class MixedAcct(HiddenMixin, Acct):
    class Meta:
        sti = True
        sti_type = "mixed"

    shown: str = Field(default="")


class ProxyAcct(Acct):
    class Meta:
        proxy = True


EXCLUDED: dict[type, frozenset[str]] = {
    Acct: frozenset({"secret"}),
    SubAcct: frozenset({"secret", "token"}),
    LeafAcct: frozenset({"secret", "token", "pin"}),
    MixedAcct: frozenset({"secret", "hidden"}),
    ProxyAcct: frozenset({"secret"}),
}


def test_excluded_fields() -> None:
    print("\n=== excluded fields ===")
    for model, excluded in EXCLUDED.items():
        check(
            f"{model.__name__}._meta.excluded_fields",
            model._meta.excluded_fields == excluded,
            f"{sorted(model._meta.excluded_fields)} != {sorted(excluded)}",
        )
        values = {name: f"v-{name}" for name in model._meta.fields if name != "id"}
        values.pop("created_at", None)
        values.pop("updated_at", None)
        values.pop("type", None)
        row = model(id=1, **values).to_dict()
        leaked = sorted(excluded & row.keys())
        check(
            f"{model.__name__}.to_dict() omits every excluded field",
            not leaked,
            f"leaked {leaked}",
        )
        kept = sorted(name for name in model._meta.fields if name not in excluded)
        check(
            f"{model.__name__}.to_dict() keeps every other column",
            sorted(row) == kept,
            f"{sorted(row)} != {kept}",
        )


# ── The builder is the only construction, and names every field ──────────

#: Computed from the class and its columns, for every kind of model.
DERIVED: frozenset[str] = frozenset(
    {
        "excluded_fields",
        "vector_columns",
        "custom_field_columns",
        "timestamptz_columns",
        "file_columns",
        "row_scope_column",
    }
)
#: What describes the TABLE: a proxy or single-table child carries its owner's.
TABLE_OPTIONS: frozenset[str] = frozenset(
    {
        "table",
        "unlogged",
        "append_only",
        "change_token",
        "hash_partition",
        "database",
        "acyclic_parent",
        "write_authority",
        # The columns fixed at insert are held by a trigger on the table.
        "column_freeze",
        # So is a journal's balance: a deferred trigger on the table.
        "balanced_by",
        "file_storage",
        "cache_ttl_seconds",
        # Permissions scope the table's rows: resolved by the owning class
        # (declared, else its class name), carried by a proxy or STI child.
        "permission_name",
        "unique_together",
        # The Unique keys in Meta.constraints and which of them are NULLS NOT
        # DISTINCT: table keys, carried with unique_together.
        "uniques",
        "nulls_not_distinct",
        "indexes",
        "constraints",
        # A counter trigger and a search document are installed on the table,
        # so a proxy or single-table child carries its owner's and may not
        # declare its own.
        "counters",
        # A running balance is kept by statement triggers on the journal table.
        "balances",
        "search",
        # How the table is kept and documented (Meta.storage, Meta.comment),
        # and the functions and views it owns: one table, one of each.
        "storage",
        "comment",
        "functions",
        "views",
        "sql_triggers",
    }
)
#: Which class this is and where it sits in its hierarchy.
IDENTITY: frozenset[str] = frozenset(
    {
        "pk_field",
        "auto_field",
        "fields",
        "abstract",
        "proxy",
        "parents",
        "sti_column",
        "sti_type",
        "sti_child_fields",
        "sti_types",
    }
)
#: The owner-only registries, filled after construction.
OWNER_REGISTRIES: frozenset[str] = frozenset({"sti_child_fields", "sti_types"})


def _tablemeta_constructions() -> list[tuple[str, frozenset[str]]]:
    """Every ``TableMeta(...)`` call in models.py: (enclosing function, keywords)."""
    source = Path(inspect.getfile(models_module)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    found: list[tuple[str, frozenset[str]]] = []

    def walk(node: ast.AST, enclosing: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = enclosing
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Name)
                and child.func.id == "TableMeta"
            ):
                keywords = frozenset(k.arg for k in child.keywords if k.arg)
                found.append((name, keywords))
            walk(child, name)

    walk(tree, "<module>")
    return found


def test_one_builder() -> None:
    print("\n=== one builder ===")
    init_fields = frozenset(f.name for f in dataclasses.fields(TableMeta) if f.init)
    unclassified = sorted(init_fields - DERIVED - TABLE_OPTIONS - IDENTITY)
    check(
        "every TableMeta field is classified by this gate",
        not unclassified,
        f"unclassified {unclassified}: say whether it is derived, a table "
        f"option or identity, and what a proxy / single-table child carries",
    )
    calls = _tablemeta_constructions()
    check(
        "models.py constructs TableMeta in exactly one place",
        len(calls) == 1,
        f"{[c[0] for c in calls]}",
    )
    check(
        "that place is _build_table_meta",
        [c[0] for c in calls] == ["_build_table_meta"],
        f"{[c[0] for c in calls]}",
    )
    if calls:
        missing = sorted(init_fields - OWNER_REGISTRIES - calls[0][1])
        check(
            "the builder names every TableMeta init field",
            not missing,
            f"left to default: {missing}",
        )


def _oracle_declared(model: type, fname: str) -> FieldInfo | None:
    for klass in model.__mro__:
        declared = klass.__dict__.get(fname)
        if declared is not None:
            return declared if isinstance(declared, FieldInfo) else None
    return None


def test_every_model_derives_its_sets() -> None:
    print("\n=== every registered model ===")
    checked = 0
    for model in list(_model_registry.values()):
        meta = model._meta
        declared = {f: _oracle_declared(model, f) for f in meta.fields}
        excluded = frozenset(f for f, d in declared.items() if d and d.exclude)
        vectors = frozenset(
            f for f, d in declared.items() if d and d.vector_dimensions is not None
        )
        checked += 1
        check(
            f"{model.__qualname__} excluded_fields",
            meta.excluded_fields == excluded,
            f"{sorted(meta.excluded_fields)} != {sorted(excluded)}",
        )
        check(
            f"{model.__qualname__} vector_columns",
            meta.vector_columns == vectors,
            f"{sorted(meta.vector_columns)} != {sorted(vectors)}",
        )
        owner = _table_owner(model)
        if owner is model:
            continue
        for option in sorted(TABLE_OPTIONS - {"cache_ttl_seconds"}):
            # dynamic-attr: comparing one named TableMeta field across two models, by the name the classification above lists
            ours, theirs = getattr(meta, option), getattr(owner._meta, option)
            same = ours is theirs if isinstance(ours, list) else ours == theirs
            check(
                f"{model.__qualname__} carries {owner.__qualname__}'s {option}",
                same,
                f"{ours!r} vs {theirs!r}",
            )
    check("the registry held models to check", checked >= len(EXCLUDED))


def _table_owner(model: type) -> type:
    """The class the table is created from: the one whose parents do not hold it."""
    owner = model
    while True:
        for parent in owner._meta.parents:
            if parent._meta.table == owner._meta.table:
                owner = parent
                break
        else:
            return owner


# ── A flat concrete model and a child with the same declarations ─────────


class Tint(enum.Enum):
    RED = "red"
    BLUE = "blue"


class FlatBase(TimestampMixin):
    class Meta:
        table = "stimeta_flat_base"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="flatbase")
    name: str = Field(default="")
    secret: str = Field(default="", exclude=True)


class FlatChild(FlatBase):
    class Meta:
        sti = True
        sti_type = "flatchild"

    token: str = Field(default="", exclude=True)
    tint: Tint | None = Field(default=None)
    code: str = create_field(UUIDField(), default="")
    embedding: list[float] | None = VectorField(dimensions=3)


class Flat(TimestampMixin):
    class Meta:
        table = "stimeta_flat"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="flatbase")
    name: str = Field(default="")
    secret: str = Field(default="", exclude=True)
    token: str = Field(default="", exclude=True)
    tint: Tint | None = Field(default=None)
    code: str = create_field(UUIDField(), default="")
    embedding: list[float] | None = VectorField(dimensions=3)


#: The per-class flags the hydration and construction paths read.
CLASS_FLAGS: tuple[str, ...] = (
    "__dhi_from_record_fast__",
    "__dhi_bulk_construct_fast__",
    "__dhi_enum_coercers__",
    "__dhi_field_names_set__",
    "__dhi_store_is_objects__",
    "__dhi_model_frozen__",
)


def test_flat_and_child_agree() -> None:
    print("\n=== flat concrete vs STI child ===")
    flat, child = Flat._meta, FlatChild._meta
    check(
        "the two declare the same columns",
        set(flat.fields) == set(child.fields),
        f"{sorted(set(flat.fields) ^ set(child.fields))}",
    )
    for name in sorted(DERIVED):
        # dynamic-attr: comparing one named TableMeta field across two models, by the name DERIVED lists
        ours, theirs = getattr(child, name), getattr(flat, name)
        if name == "custom_field_columns":
            ours = {k: type(v) for k, v in ours.items()}
            theirs = {k: type(v) for k, v in theirs.items()}
        check(f"child {name} == flat {name}", ours == theirs, f"{ours} != {theirs}")
    check(
        "child db_default_columns == flat",
        child.db_default_columns == flat.db_default_columns,
    )
    for flag in CLASS_FLAGS:
        # dynamic-attr: the hydration flags are class attributes the validation metaclass and ModelMeta write, compared by name
        ours, theirs = getattr(FlatChild, flag), getattr(Flat, flag)
        check(f"child {flag} == flat", ours == theirs, f"{ours!r} != {theirs!r}")
    check(
        "the child coerces its enum column",
        FlatChild.__dhi_enum_coercers__.get("tint") is Tint,
        f"{FlatChild.__dhi_enum_coercers__}",
    )


# ── Table options are the owner's; re-routing a table is refused ─────────


class Routed(TimestampMixin):
    class Meta:
        table = "stimeta_routed"
        database = "stimeta_elsewhere"
        cache_ttl_seconds = 30
        unlogged = True

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="routed")


class RoutedChild(Routed):
    class Meta:
        sti = True
        sti_type = "routed_child"


class RoutedProxy(Routed):
    class Meta:
        proxy = True


def _declare_rerouted_child() -> type:
    class Rerouted(Routed):
        class Meta:
            sti = True
            sti_type = "rerouted"
            database = "somewhere_else"

    return Rerouted


def _declare_searching_child() -> type:
    class Searching(Routed):
        class Meta:
            sti = True
            sti_type = "searching"
            search = SearchSpec(fields=("type",))

    return Searching


def test_table_options() -> None:
    print("\n=== table options ===")
    for model in (RoutedChild, RoutedProxy):
        meta = model._meta
        got = (meta.database, meta.cache_ttl_seconds, meta.unlogged)
        check(
            f"{model.__name__} routes, caches and logs as its table does",
            got == ("stimeta_elsewhere", 30, True),
            f"{got}",
        )
    check(
        "SubAcct carries Acct's unique_together",
        SubAcct._meta.unique_together is Acct._meta.unique_together,
    )
    try:
        _declare_rerouted_child()
    except TypeError as exc:
        check(
            "a child re-routing its table is refused",
            "database" in str(exc) and "stimeta_routed" in str(exc),
            f"{exc}",
        )
    else:
        check("a child re-routing its table is refused", False, "accepted")
    try:
        _declare_searching_child()
    except TypeError as exc:
        check(
            "a child declaring its own search document is refused",
            "Meta.search" in str(exc) and "stimeta_routed" in str(exc),
            f"{exc}",
        )
    else:
        check("a child declaring its own search document is refused", False, "accepted")


# ── A mixin listed only on the child ─────────────────────────────────────


class Ledger(TimestampMixin):
    class Meta:
        table = "stimeta_ledgers"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="ledger")
    title: str = Field(default="")


class SoftLine(SoftDeleteMixin, Ledger):
    class Meta:
        sti = True
        sti_type = "soft"


class PlainLine(Ledger):
    class Meta:
        sti = True
        sti_type = "plain"


class SoftRoot(SoftDeleteMixin, TimestampMixin):
    class Meta:
        table = "stimeta_soft_roots"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="softroot")
    title: str = Field(default="")


class SoftAgainMixin(Model):
    """A second mixin bringing the soft-delete queryset the parent already composed."""

    class Meta:
        abstract = True

    _queryset_class = SoftDeleteQuerySet


class TwiceSoft(TenantMixin, SoftAgainMixin, SoftRoot):
    """Soft-delete from parent and child; a tenant scope on the child only."""

    class Meta:
        sti = True
        sti_type = "twice"


def _hooks_bound(cls: type, owner: type) -> bool:
    if owner not in cls.__mro__:
        return False
    for hook in ("_build_where_tree", "_mixin_cache_key", "_collect_mixin_params"):
        if hook not in owner.__dict__:
            continue
        mro = cls.__mro__
        expected = None
        for base in mro[mro.index(owner) + 1 :]:
            expected = base.__dict__.get(hook)
            if expected is not None:
                break
        if cls.__dict__.get(successor_slot(owner, hook)) is not expected:
            return False
    return True


def test_child_only_mixin_shape() -> None:
    print("\n=== child-only queryset mixin: shape ===")
    soft_cls = type(SoftLine.objects)
    check(
        "a child-only SoftDelete is on the child's queryset",
        issubclass(soft_cls, SoftDeleteQuerySet)
        and soft_cls.__bases__[-1] is STIQuerySet,
        f"{soft_cls.__mro__}",
    )
    check(
        "the child-only mixin's successors are bound on the composed class",
        _hooks_bound(soft_cls, SoftDeleteQuerySet),
    )
    sql = SoftLine.objects.filter(title="x").to_sql().sql
    check(
        "the child's SELECT filters soft-deleted rows",
        '"is_deleted" = FALSE' in sql and '"type" = $2' in sql,
        sql,
    )
    sql = PlainLine.objects.filter(title="x").to_sql().sql
    check(
        "a sibling without the mixin is not filtered by it",
        "is_deleted" not in sql,
        sql,
    )

    twice = type(TwiceSoft.objects)
    mro = twice.__mro__
    check(
        "child mixins first, then the parent's, then the discriminator",
        TenantQuerySet in mro
        and mro.index(TenantQuerySet)
        < mro.index(SoftDeleteQuerySet)
        < mro.index(STIQuerySet),
        f"{mro}",
    )
    check(
        "a mixin on both parent and child is composed once",
        twice.__bases__.count(SoftDeleteQuerySet) == 1,
        f"{twice.__bases__}",
    )
    check(
        "the tenant and soft-delete successors are bound on the composed class",
        _hooks_bound(twice, TenantQuerySet) and _hooks_bound(twice, SoftDeleteQuerySet),
    )
    with tenant_context(7):
        sql = TwiceSoft.objects.filter(title="x").to_sql().sql
    check("one soft-delete clause", sql.count('"is_deleted" = FALSE') == 1, sql)
    check("the child-only tenant scope applies", '"tenant_id" = ' in sql, sql)


# ── Custom-field columns judged by their db_type ─────────────────────────


class Coded(TimestampMixin):
    class Meta:
        table = "stimeta_coded"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="coded")


class CodedA(Coded):
    class Meta:
        sti = True
        sti_type = "a"

    ref: str = create_field(UUIDField(), default="")
    tone: str = Field(default="")


def _declare_same_custom() -> type:
    class CodedB(Coded):
        class Meta:
            sti = True
            sti_type = "b"

        ref: str = create_field(UUIDField(), default="")

    return CodedB


def _declare_other_custom() -> type:
    class CodedC(Coded):
        class Meta:
            sti = True
            sti_type = "c"

        tone: str = create_field(ColorField(), default="")

    return CodedC


def test_custom_field_conflicts() -> None:
    print("\n=== custom-field column conflicts ===")
    try:
        _declare_same_custom()
    except TypeError as exc:
        check("a sibling declaring the same UUID column is accepted", False, f"{exc}")
    else:
        check("a sibling declaring the same UUID column is accepted", True)
    try:
        _declare_other_custom()
    except TypeError as exc:
        check(
            "a VARCHAR(7) column over a sibling's TEXT column is refused",
            "tone" in str(exc) and "varchar(7)" in str(exc),
            f"{exc}",
        )
    else:
        check(
            "a VARCHAR(7) column over a sibling's TEXT column is refused",
            False,
            "accepted",
        )


# ── Indexes a child declares ──────────────────────────────────────────────


class SlugMixin(Model):
    class Meta:
        abstract = True
        indexes = [Index(fields=("slug",), name="ix_stimeta_slug")]

    slug: str | None = Field(default=None)


class Shelf(TimestampMixin):
    class Meta:
        table = "stimeta_shelves"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="shelf")
    title: str = Field(default="")


class Book(SlugMixin, Shelf):
    class Meta:
        sti = True
        sti_type = "book"
        indexes = [Index(fields=("rank", "-title"))]

    rank: int | None = Field(default=None)
    code: str | None = Field(default=None, index=True)
    serial: str | None = Field(default=None, unique=True)


class Scroll(SlugMixin, Shelf):
    """Shares the mixin index with a sibling: the same index, once."""

    class Meta:
        sti = True
        sti_type = "scroll"


class Vec(TimestampMixin):
    class Meta:
        table = "stimeta_vecs"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="vec")
    title: str = Field(default="")


class VecChild(Vec):
    class Meta:
        sti = True
        sti_type = "vecchild"

    embedding: list[float] | None = VectorField(dimensions=3)


EXPECTED_INDEXES: dict[type, tuple[str, ...]] = {
    Shelf: (
        "ix_stimeta_slug",
        "idx_stimeta_shelves_rank_title",
        "idx_stimeta_shelves_code",
        "uq_stimeta_shelves_serial",
    ),
    Vec: ("idx_stimeta_vecs_embedding",),
}


def _declare_clashing_index() -> type:
    class Tome(Shelf):
        class Meta:
            sti = True
            sti_type = "tome"
            indexes = [Index(fields=("title",), name="ix_stimeta_slug")]

    return Tome


def test_index_registration() -> None:
    print("\n=== child indexes on the owner ===")
    for owner, names in EXPECTED_INDEXES.items():
        table = owner._meta.table
        declared = [_index_ddl_name(table, i) for i in owner._meta.indexes]
        ddl = "\n".join(generate_ddl_for_model(owner))
        for name in names:
            check(f"{table} declares {name}", name in declared, f"{declared}")
            check(f"{table} DDL creates {name}", f" {name} ON " in ddl, ddl)
        check(
            f"{table} lists each index once",
            len(declared) == len(set(declared)),
            f"{declared}",
        )
    ddl = "\n".join(generate_ddl_for_model(Vec))
    check(
        "the vector index uses hnsw",
        "USING hnsw" in ddl and "vector_cosine_ops" in ddl,
        ddl,
    )
    try:
        _declare_clashing_index()
    except TypeError as exc:
        check(
            "a clashing index name is refused", "ix_stimeta_slug" in str(exc), f"{exc}"
        )
    else:
        check("a clashing index name is refused", False, "accepted")


# ── Database ──────────────────────────────────────────────────────────────

ROOTS: tuple[type, ...] = (Acct, Ledger, SoftRoot, Shelf, Vec)


async def test_rows(db: Database) -> None:
    print("\n=== rows ===")
    leaf = LeafAcct(name="l", secret="s1", token="t1", pin="p1", label="x")
    await leaf.save()
    read = await LeafAcct.objects.filter(name="l").all()
    got = [r.to_dict() for r in read]
    check(
        "a stored three-level child reads back without its excluded fields",
        len(got) == 1 and not ({"secret", "token", "pin"} & got[0].keys()),
        f"{got}",
    )
    check(
        "the excluded values are stored",
        len(read) == 1
        and (read[0].secret, read[0].token, read[0].pin) == ("s1", "t1", "p1"),
    )

    try:
        await VecChild(title="v", embedding=[0.25, 0.5, 1.0]).save()
    except DatabaseError as exc:
        check("a child's VectorField is stored", False, f"{type(exc).__name__}: {exc}")
    rows = await VecChild.objects.filter(title="v").all()
    got = [list(r.embedding) for r in rows]
    check("a child's VectorField round-trips", got == [[0.25, 0.5, 1.0]], f"{got}")

    keep = SoftLine(title="keep")
    await keep.save()
    gone = SoftLine(title="gone")
    await gone.save()
    await gone.delete()
    await PlainLine(title="plain").save()
    live = sorted(r.title for r in await SoftLine.objects.all())
    check("a child-only SoftDelete hides the deleted row", live == ["keep"], f"{live}")
    manager = SoftLine.objects
    every = (
        sorted(r.title for r in await manager.with_deleted().all())
        if isinstance(manager, SoftDeleteQuerySet)
        else []
    )
    check("with_deleted() brings it back", every == ["gone", "keep"], f"{every}")
    stored = await db.query_val(
        'SELECT "is_deleted" FROM "stimeta_ledgers" WHERE "title" = $1', "gone"
    )
    check("the row is marked, not removed", stored is True, f"{stored!r}")


async def test_index_tables(db: Database) -> None:
    print("\n=== indexes on the tables ===")
    schema = await db.query_val("SELECT current_schema()")
    tables = frozenset(m._meta.table for m in EXPECTED_INDEXES)
    snapshot = await DatabaseIntrospector.introspect(
        db, schema=schema, only_tables=tables
    )
    for owner, names in EXPECTED_INDEXES.items():
        live = {i.name for i in snapshot.tables[owner._meta.table].indexes}
        missing = sorted(n for n in names if n not in live)
        check(
            f"{owner._meta.table} has the child indexes",
            not missing,
            f"missing {missing}",
        )
    schemas = [s for s in ModelExtractor.extract_all() if s.table in tables]
    ops = SchemaDiffer.diff(schemas, snapshot)
    check(
        "the created tables have nothing to migrate",
        not ops,
        "; ".join(sorted(op.description() for op in ops)),
    )


async def run_db_checks() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await db.execute("CREATE EXTENSION IF NOT EXISTS vector")
        for root in ROOTS:
            await create_table_for_model(root, db=db, drop=True)
        await test_rows(db)
        await test_index_tables(db)
        for root in reversed(ROOTS):
            await db.execute(f'DROP TABLE IF EXISTS "{root._meta.table}" CASCADE')
    finally:
        await db.disconnect()


def main() -> bool:
    test_excluded_fields()
    test_one_builder()
    test_flat_and_child_agree()
    test_table_options()
    test_child_only_mixin_shape()
    test_custom_field_conflicts()
    test_index_registration()
    test_every_model_derives_its_sets()
    asyncio.run(run_db_checks())
    return finish()


if __name__ == "__main__":
    run_main(main)
