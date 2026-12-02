#!/usr/bin/env python3
# hyper-test: unit
"""The queryset mixins reach their MRO successor without a closure cell.

Run: uv run hyper-test mixin_queryset_successors

What was wrong
--------------
The soft-delete, versioned and tenant querysets chained every per-query hook —
``_build_where_tree``, ``_mixin_cache_key``, ``_collect_mixin_params``, and the
``__init__``/``_clone`` pair every chain step runs — through a zero-argument
``super()``. That compiles to a ``__class__`` free variable, and every call
loads the closure cell holding it: one object every thread in the process
shares, so on free-threaded 3.14 twenty-four threads compiling queries on a
mixin model contended on it once per hook per query. A mixin cannot simply
name its base instead, because what follows it depends on the model it was
composed into: a tenant-scoped soft-delete model runs the tenant hook, then the
soft-delete hook, then ``QuerySet``'s, and a single-table child of it runs the
discriminator layer between the last mixin and ``QuerySet``.

What this proves
----------------
Shape: every per-query hook the three mixin querysets define carries no free
variable and does not reference ``super``, and every queryset class a model in
the registry was built with — composed, single-table, or a mixin's own — has
its successors bound on ITSELF, each one the implementation ``super()`` would
have found from that mixin's position in that class's MRO. The classes are
pinned with their MRO.

Behaviour: the SQL, bind parameters, compiled-SQL cache key and cache-hit bind
values of a model composing all three mixins, listed in two opposite orders, on
a plain model and on a single-table child of each, with a tenant active and
without, through every escape hatch and through ``update``/``delete`` — equal
to ``SNAPSHOT``, which was recorded from the tree BEFORE the conversion. An
application's own queryset mixin written with ``super()`` composes between two
of them and is still reached. The ``update`` cases are the statement
``update()`` sends — the ``updated_at`` stamp in the SET (its bind recorded as
``STAMP``) and, on a versioned model, the superseding form — since the preview
compiles exactly that statement.

The timestamp mixin's ``save`` — every model's write — is held to the same
rule: every model that lists it binds the ``save`` that follows it on itself.

Put one ``super()`` back and the shape checks name the method; bind a
successor from the wrong position and the snapshot checks name the case.

Measured peak RSS: 170 MB.
"""

from datetime import datetime

from hyperdjango.immortal import is_immortal
from hyperdjango.mixins import (
    SoftDeleteMixin,
    SoftDeleteQuerySet,
    TimestampMixin,
    VersionedMixin,
    VersionedQuerySet,
)
from hyperdjango.models import Field, Model
from hyperdjango.mrobind import successor_slot
from hyperdjango.query import QuerySet, _model_registry
from hyperdjango.tenancy import TenantMixin, TenantQuerySet, tenant_context
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.where import WhereNode

#: The hooks a query runs on its queryset: the two a chain step runs (``_clone``
#: builds the next queryset through ``__init__``), the WHERE tree a compile
#: builds, and the two the compiled-SQL cache's hit path asks for instead.
HOOKS: tuple[str, ...] = (
    "__init__",
    "_clone",
    "_build_where_tree",
    "_mixin_cache_key",
    "_collect_mixin_params",
)

#: The framework's queryset mixins, whose hooks must reach their successor
#: through the class rather than through ``super()``.
MIXIN_QUERYSETS: tuple[type, ...] = (
    SoftDeleteQuerySet,
    VersionedQuerySet,
    TenantQuerySet,
)


# ── An application mixin, written the ordinary way ────────────────────────


class ArchivedQuerySet(QuerySet):
    """Hides archived rows — an application's queryset, reaching on via super()."""

    def __init__(self, *args, include_archived: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._include_archived = include_archived

    def _clone(self, **kwargs):
        qs = super()._clone(**kwargs)
        qs._include_archived = self._include_archived
        return qs

    def with_archived(self):
        qs = self._clone()
        qs._include_archived = True
        return qs

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        root = super()._build_where_tree(table_alias, join_aliases)
        if not self._include_archived:
            root.children.append(WhereNode(template='"archived" = FALSE'))
        return root

    def _mixin_cache_key(self):
        return ("arch", self._include_archived) + super()._mixin_cache_key()


class ArchivedMixin(Model):
    class Meta:
        abstract = True

    _queryset_class = ArchivedQuerySet

    archived: bool = Field(default=False)


# ── Models: all three framework mixins, in two listing orders ─────────────


class MqsForward(TenantMixin, SoftDeleteMixin, VersionedMixin, TimestampMixin):
    class Meta:
        table = "mqs_forward"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="forward", max_length=32)
    title: str = Field(default="", max_length=80)


class MqsForwardChild(MqsForward):
    class Meta:
        sti = True
        sti_type = "child"


class MqsReverse(VersionedMixin, SoftDeleteMixin, TenantMixin, TimestampMixin):
    class Meta:
        table = "mqs_reverse"

    id: int = Field(primary_key=True, auto=True)
    type: str = Field(default="reverse", max_length=32)
    title: str = Field(default="", max_length=80)


class MqsReverseChild(MqsReverse):
    class Meta:
        sti = True
        sti_type = "child"


class MqsSandwich(TenantMixin, ArchivedMixin, SoftDeleteMixin, TimestampMixin):
    """An application's mixin composed BETWEEN two of the framework's."""

    class Meta:
        table = "mqs_sandwich"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="", max_length=80)


class MqsSoftOnly(SoftDeleteMixin, TimestampMixin):
    """One mixin: the manager's class is the mixin's own queryset class."""

    class Meta:
        table = "mqs_soft_only"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(default="", max_length=80)


MODELS: tuple[type, ...] = (
    MqsForward,
    MqsForwardChild,
    MqsReverse,
    MqsReverseChild,
    MqsSandwich,
    MqsSoftOnly,
)

#: What one case observed: the SELECT/UPDATE/DELETE SQL and its bind values,
#: or the compiled-SQL cache key and the cache-hit bind values.
Observed = tuple[str, tuple[int | str | bool, ...]]

#: Stands in for TimestampMixin's ``updated_at`` stamp in an UPDATE's binds:
#: the stamp is the clock at compile time, not part of the statement's shape.
STAMP = "<updated_at stamp>"


def _case(compiled_sql: str, params: list[int | str | bool | datetime]) -> Observed:
    return (
        compiled_sql,
        tuple(STAMP if isinstance(p, datetime) else p for p in params),
    )


def _observe_model(model: type, out: dict[str, Observed]) -> None:
    name = model.__name__
    with tenant_context(7):
        base = model.objects.filter(title="x")
        compiled = base.to_sql()
        out[f"{name} scoped select"] = _case(compiled.sql, compiled.params)
        compiled = base.to_sql(kind="update", update_values={"title": "y"})
        out[f"{name} scoped update"] = _case(compiled.sql, compiled.params)
        compiled = base.to_sql(kind="delete")
        out[f"{name} scoped delete"] = _case(compiled.sql, compiled.params)
        params: list[int | str | bool] = []
        base._collect_mixin_params(params)
        out[f"{name} scoped cache key"] = _case(repr(base._mixin_cache_key()), params)
        compiled = base.with_deleted().to_sql()
        out[f"{name} with_deleted"] = _case(compiled.sql, compiled.params)
        # A JOINed query hands the hooks the base table's alias, and each
        # mixin clause must name it.
        aliased_sql, aliased_params, _next = base._build_where_tree("t0").compile()
        out[f"{name} aliased tree"] = _case(aliased_sql, aliased_params)
        if model is MqsSoftOnly:
            chained = base.with_deleted().filter(id=3).order_by("id")
        else:
            compiled = base.unscoped().to_sql()
            out[f"{name} unscoped"] = _case(compiled.sql, compiled.params)
            chained = base.unscoped().with_deleted().filter(id=3).order_by("id")
        compiled = chained.to_sql()
        out[f"{name} chained escapes"] = _case(compiled.sql, compiled.params)
        params = []
        chained._collect_mixin_params(params)
        out[f"{name} chained cache key"] = _case(
            repr(chained._mixin_cache_key()), params
        )
        if model is not MqsSandwich and model is not MqsSoftOnly:
            compiled = base.with_versions().to_sql()
            out[f"{name} with_versions"] = _case(compiled.sql, compiled.params)
        if model is MqsSandwich:
            compiled = base.with_archived().to_sql()
            out[f"{name} with_archived"] = _case(compiled.sql, compiled.params)
    unscoped_ctx = model.objects.filter(title="x")
    compiled = unscoped_ctx.to_sql()
    out[f"{name} no tenant select"] = _case(compiled.sql, compiled.params)
    params = []
    unscoped_ctx._collect_mixin_params(params)
    out[f"{name} no tenant cache key"] = _case(
        repr(unscoped_ctx._mixin_cache_key()), params
    )


def observe() -> dict[str, Observed]:
    """Every case, keyed by a name the failure message carries."""
    out: dict[str, Observed] = {}
    for model in MODELS:
        _observe_model(model, out)
    return out


#: Recorded from the tree before the mixin hooks stopped using ``super()``.
#: The tenant part of the scoped cache keys is `'t', 'scoped'` since every
#: tenant shares one compiled template (the tenant id is a bound value).
SNAPSHOT: dict[str, Observed] = {
    "MqsForward aliased tree": (
        '"t0"."title" = $1 AND "t0"."is_current" = TRUE AND "t0"."is_deleted" = FALSE AND "t0"."tenant_id" = $2',
        ("x", 7),
    ),
    "MqsForward chained cache key": ("('t', 'unscoped', 'sd', True, 'ver', False)", ()),
    "MqsForward chained escapes": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "id" = $2 AND "is_current" = TRUE ORDER BY "mqs_forward"."id" ASC',
        ("x", 3),
    ),
    "MqsForward no tenant cache key": ("('t', 'empty', 'sd', False, 'ver', False)", ()),
    "MqsForward no tenant select": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "is_current" = TRUE AND "is_deleted" = FALSE AND 1 = 0',
        ("x",),
    ),
    "MqsForward scoped cache key": (
        "('t', 'scoped', 'sd', False, 'ver', False)",
        (7,),
    ),
    "MqsForward scoped delete": (
        'DELETE FROM "mqs_forward" WHERE "title" = $1 AND "is_current" = TRUE AND "is_deleted" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsForward scoped select": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "is_current" = TRUE AND "is_deleted" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsForward scoped update": (
        'WITH hd_superseded AS (UPDATE "mqs_forward" SET "title" = $1, "updated_at" = $2, "version" = ("version" + $3::INTEGER) WHERE "title" = $4 AND "is_current" = TRUE AND "is_deleted" = FALSE AND "tenant_id" = $5 RETURNING WITH (OLD AS hd_old, NEW AS hd_new) hd_old."tenant_id" AS "o0", hd_old."is_deleted" AS "o1", hd_old."deleted_at" AS "o2", hd_old."version" AS "o3", hd_old."entity_id" AS "o4", hd_old."created_at" AS "o5", hd_old."updated_at" AS "o6", hd_old."type" AS "o7", hd_old."title" AS "o8"), hd_history AS (INSERT INTO "mqs_forward" ("tenant_id", "is_deleted", "deleted_at", "version", "entity_id", "created_at", "updated_at", "type", "title", "is_current") SELECT "o0", "o1", "o2", "o3", "o4", "o5", "o6", "o7", "o8", FALSE FROM hd_superseded) SELECT count(*) AS written FROM hd_superseded',
        ("y", "<updated_at stamp>", 1, "x", 7),
    ),
    "MqsForward unscoped": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "is_current" = TRUE AND "is_deleted" = FALSE',
        ("x",),
    ),
    "MqsForward with_deleted": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "is_current" = TRUE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsForward with_versions": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "is_deleted" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsForwardChild aliased tree": (
        '"t0"."title" = $1 AND "t0"."type" = $2 AND "t0"."is_current" = TRUE AND "t0"."is_deleted" = FALSE AND "t0"."tenant_id" = $3',
        ("x", "child", 7),
    ),
    "MqsForwardChild chained cache key": (
        "('t', 'unscoped', 'sd', True, 'ver', False, 'sti', 'type', 'child')",
        ("child",),
    ),
    "MqsForwardChild chained escapes": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "id" = $2 AND "type" = $3 AND "is_current" = TRUE ORDER BY "mqs_forward"."id" ASC',
        ("x", 3, "child"),
    ),
    "MqsForwardChild no tenant cache key": (
        "('t', 'empty', 'sd', False, 'ver', False, 'sti', 'type', 'child')",
        ("child",),
    ),
    "MqsForwardChild no tenant select": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "type" = $2 AND "is_current" = TRUE AND "is_deleted" = FALSE AND 1 = 0',
        ("x", "child"),
    ),
    "MqsForwardChild scoped cache key": (
        "('t', 'scoped', 'sd', False, 'ver', False, 'sti', 'type', 'child')",
        ("child", 7),
    ),
    "MqsForwardChild scoped delete": (
        'DELETE FROM "mqs_forward" WHERE "title" = $1 AND "type" = $2 AND "is_current" = TRUE AND "is_deleted" = FALSE AND "tenant_id" = $3',
        ("x", "child", 7),
    ),
    "MqsForwardChild scoped select": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "type" = $2 AND "is_current" = TRUE AND "is_deleted" = FALSE AND "tenant_id" = $3',
        ("x", "child", 7),
    ),
    "MqsForwardChild scoped update": (
        'WITH hd_superseded AS (UPDATE "mqs_forward" SET "title" = $1, "updated_at" = $2, "version" = ("version" + $3::INTEGER) WHERE "title" = $4 AND "type" = $5 AND "is_current" = TRUE AND "is_deleted" = FALSE AND "tenant_id" = $6 RETURNING WITH (OLD AS hd_old, NEW AS hd_new) hd_old."tenant_id" AS "o0", hd_old."is_deleted" AS "o1", hd_old."deleted_at" AS "o2", hd_old."version" AS "o3", hd_old."entity_id" AS "o4", hd_old."created_at" AS "o5", hd_old."updated_at" AS "o6", hd_old."type" AS "o7", hd_old."title" AS "o8"), hd_history AS (INSERT INTO "mqs_forward" ("tenant_id", "is_deleted", "deleted_at", "version", "entity_id", "created_at", "updated_at", "type", "title", "is_current") SELECT "o0", "o1", "o2", "o3", "o4", "o5", "o6", "o7", "o8", FALSE FROM hd_superseded) SELECT count(*) AS written FROM hd_superseded',
        ("y", "<updated_at stamp>", 1, "x", "child", 7),
    ),
    "MqsForwardChild unscoped": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "type" = $2 AND "is_current" = TRUE AND "is_deleted" = FALSE',
        ("x", "child"),
    ),
    "MqsForwardChild with_deleted": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "type" = $2 AND "is_current" = TRUE AND "tenant_id" = $3',
        ("x", "child", 7),
    ),
    "MqsForwardChild with_versions": (
        'SELECT "tenant_id", "is_deleted", "deleted_at", "version", "is_current", "entity_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_forward" WHERE "title" = $1 AND "type" = $2 AND "is_deleted" = FALSE AND "tenant_id" = $3',
        ("x", "child", 7),
    ),
    "MqsReverse aliased tree": (
        '"t0"."title" = $1 AND "t0"."tenant_id" = $2 AND "t0"."is_deleted" = FALSE AND "t0"."is_current" = TRUE',
        ("x", 7),
    ),
    "MqsReverse chained cache key": ("('ver', False, 'sd', True, 't', 'unscoped')", ()),
    "MqsReverse chained escapes": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "id" = $2 AND "is_current" = TRUE ORDER BY "mqs_reverse"."id" ASC',
        ("x", 3),
    ),
    "MqsReverse no tenant cache key": ("('ver', False, 'sd', False, 't', 'empty')", ()),
    "MqsReverse no tenant select": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND 1 = 0 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x",),
    ),
    "MqsReverse scoped cache key": (
        "('ver', False, 'sd', False, 't', 'scoped')",
        (7,),
    ),
    "MqsReverse scoped delete": (
        'DELETE FROM "mqs_reverse" WHERE "title" = $1 AND "tenant_id" = $2 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x", 7),
    ),
    "MqsReverse scoped select": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "tenant_id" = $2 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x", 7),
    ),
    "MqsReverse scoped update": (
        'WITH hd_superseded AS (UPDATE "mqs_reverse" SET "title" = $1, "updated_at" = $2, "version" = ("version" + $3::INTEGER) WHERE "title" = $4 AND "tenant_id" = $5 AND "is_deleted" = FALSE AND "is_current" = TRUE RETURNING WITH (OLD AS hd_old, NEW AS hd_new) hd_old."version" AS "o0", hd_old."entity_id" AS "o1", hd_old."is_deleted" AS "o2", hd_old."deleted_at" AS "o3", hd_old."tenant_id" AS "o4", hd_old."created_at" AS "o5", hd_old."updated_at" AS "o6", hd_old."type" AS "o7", hd_old."title" AS "o8"), hd_history AS (INSERT INTO "mqs_reverse" ("version", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "type", "title", "is_current") SELECT "o0", "o1", "o2", "o3", "o4", "o5", "o6", "o7", "o8", FALSE FROM hd_superseded) SELECT count(*) AS written FROM hd_superseded',
        ("y", "<updated_at stamp>", 1, "x", 7),
    ),
    "MqsReverse unscoped": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x",),
    ),
    "MqsReverse with_deleted": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "tenant_id" = $2 AND "is_current" = TRUE',
        ("x", 7),
    ),
    "MqsReverse with_versions": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "tenant_id" = $2 AND "is_deleted" = FALSE',
        ("x", 7),
    ),
    "MqsReverseChild aliased tree": (
        '"t0"."title" = $1 AND "t0"."type" = $2 AND "t0"."tenant_id" = $3 AND "t0"."is_deleted" = FALSE AND "t0"."is_current" = TRUE',
        ("x", "child", 7),
    ),
    "MqsReverseChild chained cache key": (
        "('ver', False, 'sd', True, 't', 'unscoped', 'sti', 'type', 'child')",
        ("child",),
    ),
    "MqsReverseChild chained escapes": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "id" = $2 AND "type" = $3 AND "is_current" = TRUE ORDER BY "mqs_reverse"."id" ASC',
        ("x", 3, "child"),
    ),
    "MqsReverseChild no tenant cache key": (
        "('ver', False, 'sd', False, 't', 'empty', 'sti', 'type', 'child')",
        ("child",),
    ),
    "MqsReverseChild no tenant select": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "type" = $2 AND 1 = 0 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x", "child"),
    ),
    "MqsReverseChild scoped cache key": (
        "('ver', False, 'sd', False, 't', 'scoped', 'sti', 'type', 'child')",
        ("child", 7),
    ),
    "MqsReverseChild scoped delete": (
        'DELETE FROM "mqs_reverse" WHERE "title" = $1 AND "type" = $2 AND "tenant_id" = $3 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x", "child", 7),
    ),
    "MqsReverseChild scoped select": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "type" = $2 AND "tenant_id" = $3 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x", "child", 7),
    ),
    "MqsReverseChild scoped update": (
        'WITH hd_superseded AS (UPDATE "mqs_reverse" SET "title" = $1, "updated_at" = $2, "version" = ("version" + $3::INTEGER) WHERE "title" = $4 AND "type" = $5 AND "tenant_id" = $6 AND "is_deleted" = FALSE AND "is_current" = TRUE RETURNING WITH (OLD AS hd_old, NEW AS hd_new) hd_old."version" AS "o0", hd_old."entity_id" AS "o1", hd_old."is_deleted" AS "o2", hd_old."deleted_at" AS "o3", hd_old."tenant_id" AS "o4", hd_old."created_at" AS "o5", hd_old."updated_at" AS "o6", hd_old."type" AS "o7", hd_old."title" AS "o8"), hd_history AS (INSERT INTO "mqs_reverse" ("version", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "type", "title", "is_current") SELECT "o0", "o1", "o2", "o3", "o4", "o5", "o6", "o7", "o8", FALSE FROM hd_superseded) SELECT count(*) AS written FROM hd_superseded',
        ("y", "<updated_at stamp>", 1, "x", "child", 7),
    ),
    "MqsReverseChild unscoped": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "type" = $2 AND "is_deleted" = FALSE AND "is_current" = TRUE',
        ("x", "child"),
    ),
    "MqsReverseChild with_deleted": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "type" = $2 AND "tenant_id" = $3 AND "is_current" = TRUE',
        ("x", "child", 7),
    ),
    "MqsReverseChild with_versions": (
        'SELECT "version", "is_current", "entity_id", "is_deleted", "deleted_at", "tenant_id", "created_at", "updated_at", "id", "type", "title" FROM "mqs_reverse" WHERE "title" = $1 AND "type" = $2 AND "tenant_id" = $3 AND "is_deleted" = FALSE',
        ("x", "child", 7),
    ),
    "MqsSandwich aliased tree": (
        '"t0"."title" = $1 AND "t0"."is_deleted" = FALSE AND "archived" = FALSE AND "t0"."tenant_id" = $2',
        ("x", 7),
    ),
    "MqsSandwich chained cache key": (
        "('t', 'unscoped', 'arch', False, 'sd', True)",
        (),
    ),
    "MqsSandwich chained escapes": (
        'SELECT "tenant_id", "archived", "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_sandwich" WHERE "title" = $1 AND "id" = $2 AND "archived" = FALSE ORDER BY "mqs_sandwich"."id" ASC',
        ("x", 3),
    ),
    "MqsSandwich no tenant cache key": (
        "('t', 'empty', 'arch', False, 'sd', False)",
        (),
    ),
    "MqsSandwich no tenant select": (
        'SELECT "tenant_id", "archived", "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_sandwich" WHERE "title" = $1 AND "is_deleted" = FALSE AND "archived" = FALSE AND 1 = 0',
        ("x",),
    ),
    "MqsSandwich scoped cache key": (
        "('t', 'scoped', 'arch', False, 'sd', False)",
        (7,),
    ),
    "MqsSandwich scoped delete": (
        'DELETE FROM "mqs_sandwich" WHERE "title" = $1 AND "is_deleted" = FALSE AND "archived" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsSandwich scoped select": (
        'SELECT "tenant_id", "archived", "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_sandwich" WHERE "title" = $1 AND "is_deleted" = FALSE AND "archived" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsSandwich scoped update": (
        'UPDATE "mqs_sandwich" SET "title" = $1, "updated_at" = $2 WHERE "title" = $3 AND "is_deleted" = FALSE AND "archived" = FALSE AND "tenant_id" = $4',
        ("y", "<updated_at stamp>", "x", 7),
    ),
    "MqsSandwich unscoped": (
        'SELECT "tenant_id", "archived", "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_sandwich" WHERE "title" = $1 AND "is_deleted" = FALSE AND "archived" = FALSE',
        ("x",),
    ),
    "MqsSandwich with_archived": (
        'SELECT "tenant_id", "archived", "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_sandwich" WHERE "title" = $1 AND "is_deleted" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsSandwich with_deleted": (
        'SELECT "tenant_id", "archived", "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_sandwich" WHERE "title" = $1 AND "archived" = FALSE AND "tenant_id" = $2',
        ("x", 7),
    ),
    "MqsSoftOnly aliased tree": (
        '"t0"."title" = $1 AND "t0"."is_deleted" = FALSE',
        ("x",),
    ),
    "MqsSoftOnly chained cache key": ("('sd', True)", ()),
    "MqsSoftOnly chained escapes": (
        'SELECT "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_soft_only" WHERE "title" = $1 AND "id" = $2 ORDER BY "mqs_soft_only"."id" ASC',
        ("x", 3),
    ),
    "MqsSoftOnly no tenant cache key": ("('sd', False)", ()),
    "MqsSoftOnly no tenant select": (
        'SELECT "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_soft_only" WHERE "title" = $1 AND "is_deleted" = FALSE',
        ("x",),
    ),
    "MqsSoftOnly scoped cache key": ("('sd', False)", ()),
    "MqsSoftOnly scoped delete": (
        'DELETE FROM "mqs_soft_only" WHERE "title" = $1 AND "is_deleted" = FALSE',
        ("x",),
    ),
    "MqsSoftOnly scoped select": (
        'SELECT "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_soft_only" WHERE "title" = $1 AND "is_deleted" = FALSE',
        ("x",),
    ),
    "MqsSoftOnly scoped update": (
        'UPDATE "mqs_soft_only" SET "title" = $1, "updated_at" = $2 WHERE "title" = $3 AND "is_deleted" = FALSE',
        ("y", "<updated_at stamp>", "x"),
    ),
    "MqsSoftOnly with_deleted": (
        'SELECT "is_deleted", "deleted_at", "created_at", "updated_at", "id", "title" FROM "mqs_soft_only" WHERE "title" = $1',
        ("x",),
    ),
}


def _framework_classes(cls: type) -> list[type]:
    """The classes on ``cls``'s MRO that the platform itself defines."""
    return [base for base in cls.__mro__ if base.__module__.startswith("hyperdjango.")]


def test_hooks_carry_no_cell() -> None:
    """Every per-query hook the platform defines, on every manager's MRO.

    Walked off the classes models were actually built with — each composed and
    single-table queryset — rather than a list, so a framework queryset added
    later is held to the same shape without being named here.
    """
    owners: dict[type, None] = dict.fromkeys(MIXIN_QUERYSETS)
    for model in list(_model_registry.values()):
        owners.update(dict.fromkeys(_framework_classes(type(model.objects))))
    check(
        "the walk reached the framework's queryset classes",
        all(owner in owners for owner in MIXIN_QUERYSETS),
    )
    for owner in owners:
        for hook in HOOKS:
            function = owner.__dict__.get(hook)
            if function is None:
                continue
            code = function.__code__
            label = f"{owner.__module__}.{owner.__qualname__}.{hook}"
            check(
                f"{label} carries no free variable",
                code.co_freevars == (),
                f"freevars={code.co_freevars} — a free variable is a closure "
                f"cell every thread in the process shares, loaded per query",
            )
            check(
                f"{label} does not reference super",
                "super" not in code.co_names,
                f"co_names={code.co_names}",
            )


def _expected_successor(cls: type, owner: type, hook: str):
    mro = cls.__mro__
    for base in mro[mro.index(owner) + 1 :]:
        found = base.__dict__.get(hook)
        if found is not None:
            return found
    return None


def test_every_manager_class_binds_its_own_successors() -> None:
    seen: set[type] = set()
    for model in list(_model_registry.values()):
        cls = type(model.objects)
        if cls in seen:
            continue
        seen.add(cls)
        for owner in MIXIN_QUERYSETS:
            if owner not in cls.__mro__:
                continue
            for hook in HOOKS:
                if hook not in owner.__dict__:
                    continue
                slot = successor_slot(owner, hook)
                label = f"{cls.__name__} ({model.__name__}) {owner.__name__}.{hook}"
                check(
                    f"{label} successor bound on the class itself",
                    slot in cls.__dict__,
                    "a successor inherited from an ancestor queryset class is "
                    "that ancestor's MRO position, not this class's",
                )
                check(
                    f"{label} successor is what super() would reach",
                    cls.__dict__.get(slot) is _expected_successor(cls, owner, hook),
                )
        check(
            f"{cls.__name__} ({model.__name__}) is pinned with its MRO",
            is_immortal(cls) and all(is_immortal(base) for base in cls.__mro__),
        )
    check("the registry holds the mixin models", len(seen) >= len(MODELS))


def test_every_model_binds_the_timestamp_save() -> None:
    """``TimestampMixin.save`` hands on to what ``super()`` would have reached."""
    slot = successor_slot(TimestampMixin, "save")
    stamped = 0
    for model in list(_model_registry.values()):
        if TimestampMixin not in model.__mro__:
            continue
        stamped += 1
        check(
            f"{model.__name__} binds the save after TimestampMixin on itself",
            model.__dict__.get(slot)
            is _expected_successor(model, TimestampMixin, "save"),
        )
    check("models listing TimestampMixin were checked", stamped >= len(MODELS))
    code = TimestampMixin.__dict__["save"].__code__
    check(
        "TimestampMixin.save carries no free variable",
        code.co_freevars == () and "super" not in code.co_names,
        f"freevars={code.co_freevars} names={code.co_names}",
    )


def test_sql_matches_the_snapshot() -> None:
    observed = observe()
    check(
        "every snapshot case is still observed",
        set(observed) == set(SNAPSHOT),
        f"missing={sorted(set(SNAPSHOT) - set(observed))} "
        f"new={sorted(set(observed) - set(SNAPSHOT))}",
    )
    for key in sorted(SNAPSHOT):
        check(
            f"{key} unchanged",
            observed.get(key) == SNAPSHOT[key],
            f"got {observed.get(key)!r}, recorded {SNAPSHOT[key]!r}",
        )


def main() -> bool:
    test_hooks_carry_no_cell()
    test_every_manager_class_binds_its_own_successors()
    test_every_model_binds_the_timestamp_save()
    test_sql_matches_the_snapshot()
    return finish()


if __name__ == "__main__":
    run_main(main)
