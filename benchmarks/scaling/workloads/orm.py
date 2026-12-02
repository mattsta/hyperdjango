"""The ORM's per-query compile path, and the query cache's hit path.

Two shapes, and they touch shared state in opposite ways.

The COMPILE path is what every ``.filter(...).all()`` runs before it reaches
PostgreSQL: a ``WhereNode`` tree flattened into SQL, then a lookup in the
process-wide compiled-SQL cache which, on a hit, skips assembly and only
collects bind values. The cache is one dict every thread reads — a lock-free
read by design, and this is where that design is checked.

The HIT path is the query cache proper: a cached result handed back without
touching the database. It needs rows to have been read once, so it needs
PostgreSQL, and the runner skips it unless it was given a database. What held
it below the machine's control was the key, not the rows: the store read, the
version read, the walk that found the tables a result reads and the digest of
its SQL each took turns as the cap, and ``query_cache_result_key`` measures the
key build on its own now that it is a plan lookup and one string.

``to_sql()`` is what drives the compile path here. It is the ORM's own debug
compile preview: same ``_build_select`` the executing path calls, no database.
"""

import asyncio
import os
from collections.abc import Callable
from decimal import Decimal

from hyperdjango._hyperdjango_native import _db_execute, _db_release_thread_conn

from benchmarks.scaling.core import at_thread_end
from benchmarks.scaling.registry import ScalingWorkload, register
from benchmarks.scaling.workloads._fixtures import drive_ready_coroutine, own_str
from hyperdjango.cache import LocMemCache
from hyperdjango.database import Database, get_db, mark_loop_multiplexing, set_db
from hyperdjango.enums import StrEnum
from hyperdjango.exprcore import F
from hyperdjango.immortal import pin_class
from hyperdjango.keyset import decode_cursor, encode_cursor, keyset_listing
from hyperdjango.lookups import resolve_lookup_node
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin
from hyperdjango.models import Field, Model, insert_template, update_template
from hyperdjango.query import DeferredColumn, DeferredSpec
from hyperdjango.query_cache import (
    NO_DATABASE,
    configure_query_cache,
    get_query_cache,
)
from hyperdjango.sqlident import validate_identifier
from hyperdjango.tenancy import TenantKind, TenantMixin, set_tenant
from hyperdjango.threadstart import BlockingOffloader
from hyperdjango.validation.core import BaseModel, field_validator
from hyperdjango.where import WhereNode

_WHERE_COVERS = ("hyperdjango/where.py",)
_QUERY_COVERS = ("hyperdjango/query.py",)
_CACHE_COVERS = ("hyperdjango/query_cache.py",)
_MODEL_COVERS = ("hyperdjango/models.py",)
#: The queryset mixins every soft-deleted, versioned or tenant-scoped model
#: compiles its queries through.
_MIXIN_COVERS = ("hyperdjango/mixins.py", "hyperdjango/tenancy.py")
#: The one SQL-identifier authority: every ``order_by()`` token and every
#: ``annotate()`` alias a handler passes runs through it per request.
_IDENT_COVERS = ("hyperdjango/sqlident.py",)
#: An attribute stored onto a model is decided in two files — the ORM's
#: metaclass builds the class, and the validation base owns the write.
_WRITE_COVERS = ("hyperdjango/models.py", "hyperdjango/validation/core/model.py")

TABLE = "bench_scaling_rows"
#: Hits awaited per ``work()`` call, so event-loop entry is amortised the same
#: way on every point of the curve. Reported as operations via ``ops_per_call``.
HIT_BATCH = 32


class BenchRow(Model):
    """Deliberately minimal: the cache path is the subject, not hydration."""

    class Meta:
        table = TABLE
        cache_ttl_seconds = 300

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    body: str = Field(max_length=400)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)


class BenchSTIParent(Model):
    """The concrete model whose table a single-table child shares."""

    class Meta:
        table = "bench_scaling_sti_rows"

    id: int = Field(primary_key=True)
    type: str = Field(default="parent", max_length=32)
    title: str = Field(max_length=80)


class BenchSTIChild(BenchSTIParent):
    """A child row type, told apart by the discriminator column."""

    class Meta:
        sti = True
        sti_type = "child"

    score: int = Field(default=0)


class BenchSTISoftParent(SoftDeleteMixin):
    """A concrete parent whose manager carries a queryset mixin."""

    class Meta:
        table = "bench_scaling_sti_soft_rows"

    id: int = Field(primary_key=True)
    type: str = Field(default="parent", max_length=32)
    title: str = Field(max_length=80)


class BenchSTISoftChild(BenchSTISoftParent):
    """Its child: the soft-delete clause AND the discriminator, composed."""

    class Meta:
        sti = True
        sti_type = "child"


class BenchMixinRow(TenantMixin, SoftDeleteMixin):
    """A plain model composing two queryset mixins, the way an application does.

    Its manager is a queryset class composed from the tenant and soft-delete
    querysets, so every query it compiles runs both mixins' hooks in MRO order
    and no single-table layer sits under them.
    """

    class Meta:
        table = "bench_scaling_mixin_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


CREATE = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    id integer PRIMARY KEY,
    title varchar(80) NOT NULL,
    body text NOT NULL,
    score integer NOT NULL,
    ratio double precision NOT NULL,
    flag boolean NOT NULL
)"""


def _where_tree(value: int, name: str) -> WhereNode:
    """The tree a three-clause filter with an OR group compiles to."""
    return WhereNode(
        children=[
            WhereNode(template="score >= {}", bind_values=[value]),
            WhereNode(template="flag = {}", bind_values=[True]),
            WhereNode(
                connector="OR",
                children=[
                    WhereNode(template="title = {}", bind_values=[name]),
                    WhereNode(template="body LIKE {}", bind_values=[name + "%"]),
                ],
            ),
        ]
    )


def make_where_compile(_index: int) -> Callable[[int], None]:
    tree = _where_tree(7, own_str("row-7"))  # this thread's own tree

    def work(_i: int) -> None:
        tree.compile()

    return work


def make_model_from_record(_index: int) -> Callable[[int], None]:
    """``Model.from_record`` on a row this thread owns — one hydrated instance.

    Every result set hands one of these back per row, and the fast path builds
    the instance without running ``__init__``, then copies the row into its
    dictionary with one C-level ``update``. Whether storing onto a freshly
    built instance of a class every thread shares costs anything is what this
    row answers: the record is this thread's own, so the CLASS and what it
    holds are the only shared objects the call touches.
    """
    record: dict[str, object] = {
        "id": 7,
        "title": own_str("row-7"),
        "body": own_str("a body long enough to be a real column value"),
        "score": 3,
        "ratio": 0.5,
        "flag": True,
    }
    model = BenchRow

    def work(_i: int) -> None:
        model.from_record(dict(record))

    return work


def make_model_from_partial_record(_index: int) -> Callable[[int], None]:
    """``Model.from_partial_record`` — the row an ``only()``/``defer()`` returns.

    A narrowed query hydrates every row through this instead of
    ``from_record``: the columns it did not select are filled with placeholders
    that refuse to be read, and the fields-set reflects what actually arrived.
    It is the same per-row constructor with a different mapping to build, and
    until now it had no row of its own — the store at its end was measured only
    through its sibling, whose binding constraint is elsewhere.

    The record, the spec and its placeholders are this thread's own, so what is
    shared is the class and the store route it carries.
    """
    record: dict[str, object] = {
        "id": 7,
        "title": own_str("row-7"),
        "score": 3,
    }
    names = frozenset({own_str("body"), own_str("ratio"), own_str("flag")})
    spec = DeferredSpec(
        names=names,
        placeholders={name: DeferredColumn("BenchRow", name) for name in names},
    )
    model = BenchRow

    def work(_i: int) -> None:
        model.from_partial_record(dict(record), spec)

    return work


def make_model_from_validated_data(index: int) -> Callable[[int], None]:
    """``Model.from_validated_data`` — one row of a validated bulk insert.

    ``bulk_create_validated`` runs the SIMD batch validator over the whole list
    in one native call and then builds an instance per accepted dict through
    this constructor, which fills the keys the caller omitted from the field
    defaults and coerces enums. A bulk insert runs it once per row of the
    batch, which is the largest row count anything in the ORM hands to a
    Python-level constructor, and it had no row of its own either.

    The dict is this thread's own; the defaults plan and the class are shared.
    """
    data: dict[str, object] = {
        "id": index,
        "title": own_str("row-7"),
        "body": own_str("a body long enough to be a real column value"),
        "score": 3,
    }
    model = BenchRow

    def work(_i: int) -> None:
        model.from_validated_data(dict(data))

    return work


def make_prefetch_group_hydrate(_index: int) -> Callable[[int], None]:
    """``prefetch_related``'s grouping loop over one batch of related rows.

    A prefetch runs ONE query for all the parents in a result set and then walks
    its rows, hydrating each and filing it under its foreign key. That loop is
    the second hydration site in the ORM, and its row count is the page size
    TIMES the average number of children rather than the page size — so a
    per-row cost there is multiplied twice over.

    Eight rows, a plausible child batch for a ten-row page, all built out of
    this thread's own values. What is shared is the related model class and the
    constructor the loop reaches through it, which is the subject: reaching a
    classmethod per row builds a bound method per row around a function every
    thread shares, which is exactly what the main result loop has always
    avoided by reaching it once.
    """
    rows: list[dict[str, object]] = [
        {
            "id": i,
            "title": own_str(f"row-{i}"),
            "body": own_str("a body long enough to be a real column value"),
            "score": i,
            "ratio": 0.5,
            "flag": True,
        }
        for i in range(8)
    ]
    model = BenchRow

    def work(_i: int) -> None:
        grouped: dict[object, list[object]] = {}
        hydrate = model.from_record
        for row in rows:
            grouped.setdefault(row["score"], []).append(hydrate(dict(row)))

    return work


def make_model_attr_write(_index: int) -> Callable[[int], None]:
    """One attribute stored onto a hydrated model instance.

    ``from_record`` goes around ``BaseModel.__setattr__`` because a hydration
    is not an assignment anybody made, but plenty of per-request writes do go
    through it: ``QuerySet._populate_results`` stores one attribute per
    ANNOTATION per row of every annotated result set, and ``_apply_returned_row``
    stores one per column a RETURNING clause read back. The override reads the
    class's config and field tables before it stores, so what it costs at
    width is a question about objects a model shares, not about the store.

    The instance and the value are this thread's own; the class, its config
    and its field table are shared because an application shares them.
    """
    instance = BenchRow.from_record(
        {
            "id": 7,
            "title": own_str("row-7"),
            "body": own_str("a body long enough to be a real column value"),
            "score": 3,
            "ratio": 0.5,
            "flag": True,
        }
    )
    value = own_str("a new title")

    def work(_i: int) -> None:
        instance.title = value

    return work


def make_model_attr_write_annotation(_index: int) -> Callable[[int], None]:
    """The same store under a name the model declares no field for.

    This is the shape ``QuerySet._populate_results`` actually runs: an
    annotated SELECT hands back a column the model has never heard of, and the
    alias is stored onto the instance beside the columns it does declare. The
    row above it stores a FIELD name, which takes the same route but finds an
    existing key and a class attribute under it; this one finds neither.

    Keeping both is what makes a divergence between them visible. They were
    seventy-seven per cent apart while the assignment guard tested every name
    against the field table before storing it, and a change that reintroduces
    per-name work in the write path would separate them again.
    """
    instance = BenchRow.from_record(
        {
            "id": 7,
            "title": own_str("row-7"),
            "body": own_str("a body long enough to be a real column value"),
            "score": 3,
            "ratio": 0.5,
            "flag": True,
        }
    )
    value = own_str("an annotation value")

    def work(_i: int) -> None:
        instance.row_rank = value

    return work


def make_compiled_sql_cache_hit(_index: int) -> Callable[[int], None]:
    """A SELECT compiled through the process-wide compiled-SQL cache.

    The queryset is built once per thread and reused, so the measured call is
    the compile and nothing else: a lock-free read of one shared dict, the
    structural key that addresses it, and bind-value collection. The first call
    on each thread misses and fills; every call after is the hit path.

    Everything shared here is shared because an application shares it — the
    cache, the model, its metadata, the template that comes back. The inputs are
    this thread's own.
    """
    title = own_str("row-7")
    queryset = BenchRow.objects.filter(score__gte=1, title=title).order_by("id")

    def work(_i: int) -> None:
        queryset.to_sql()

    return work


def make_compiled_sql_cache_hit_own_qs(_index: int) -> Callable[[int], None]:
    """The same cache hit, with the queryset built inside the measured call.

    The row above hoists the chain out of the loop, which is what a benchmark
    does and NOT what a request does: a handler writes
    ``Model.objects.filter(...).order_by(...)`` and gets a fresh queryset every
    time. The difference between the two rows is that build — ``filter()``
    normalising its keyword arguments against the model's metadata, ``_clone``
    carrying the chain forward — and it is on the shared-fixture axis because
    normalising reads tables that belong to the model rather than to the caller.

    Pairing the two is what makes a result attributable: a change that moves
    this row and not the one above lives in the chain, and one that moves both
    lives in the compile.
    """
    title = own_str("row-7")

    def work(_i: int) -> None:
        BenchRow.objects.filter(score__gte=1, title=title).order_by("id").to_sql()

    return work


def make_sti_queryset_where_tree(_index: int) -> Callable[[int], None]:
    """The discriminator clause an STI model adds to every query it compiles.

    A model that shares its parent's table gets a queryset class of its own,
    generated while the class statement runs, whose ``_build_where_tree``
    appends ``type = 'child'`` to whatever the caller filtered by. That runs on
    every SELECT, UPDATE, DELETE and COUNT the child ever compiles — per QUERY,
    not per request — so what it reaches per call is a per-request path by any
    other name.

    The queryset is this thread's own clone, as a handler's chain is, and it
    carries no filters: the base tree is then empty and what the row prices is
    the overlay the generated class puts on top of it.
    """
    queryset = BenchSTIChild.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_sti_mixin_queryset_where_tree(_index: int) -> Callable[[int], None]:
    """The same overlay on a child whose parent composes a queryset mixin.

    A single-table child is filtered by everything its parent is filtered by,
    so its queryset class is the parent's mixin composition with the
    discriminator layer last: the soft-delete hook runs, chains through
    ``super()`` into the discriminator hook, and that one names ``QuerySet``.
    This row prices that composed chain beside the bare overlay above.
    """
    queryset = BenchSTISoftChild.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_mixin_queryset_where_tree(index: int) -> Callable[[int], None]:
    """The WHERE clauses two composed queryset mixins add to every query.

    A model that lists the tenant and soft-delete mixins gets a queryset class
    composed from both, and its ``_build_where_tree`` runs the tenant hook,
    which reaches the soft-delete hook, which reaches ``QuerySet``'s — on every
    SELECT, UPDATE, DELETE and COUNT the model ever compiles. No single-table
    layer is involved, so this row prices the mixin chain on its own.

    Each thread activates a tenant of its own, as a request inside
    ``TenantMiddleware`` has, so the tenant hook takes its scoped branch and
    binds a value rather than failing closed.
    """
    set_tenant(index + 1, kind=TenantKind.TENANT, slug=f"t-{index}")
    queryset = BenchMixinRow.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_mixin_queryset_hit_hooks(index: int) -> Callable[[int], None]:
    """The two mixin hooks the compiled-SQL cache's HIT path runs per query.

    A cache hit skips the WHERE tree, but it still asks the queryset for its
    mixin contribution to the cache key and for the values the mixin clauses
    bind — the hooks a scoped query runs even when nothing is compiled.
    """
    set_tenant(index + 1, kind=TenantKind.TENANT, slug=f"t-{index}")
    queryset = BenchMixinRow.objects.filter()
    params: list[int] = []

    def work(_i: int) -> None:
        queryset._mixin_cache_key()
        params.clear()
        queryset._collect_mixin_params(params)

    return work


class BenchMixinRowB(TenantMixin, SoftDeleteMixin):
    """A second model of the same composition: a composed queryset class of its own."""

    class Meta:
        table = "bench_scaling_mixin_rows_b"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class BenchMixinRowC(SoftDeleteMixin, TenantMixin):
    """The other listing order, so the soft-delete hook runs first."""

    class Meta:
        table = "bench_scaling_mixin_rows_c"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class BenchMixinRowD(SoftDeleteMixin, TenantMixin):
    """A fourth model, a fourth composed queryset class."""

    class Meta:
        table = "bench_scaling_mixin_rows_d"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


def make_mixin_queryset_hit_hooks_many(index: int) -> Callable[[int], None]:
    """The same two cache-hit hooks, round-robin over four mixin models.

    A request rarely touches one model. Each of these four has a queryset class
    composed for it, so the hooks see four receiver classes in turn, the way a
    serving thread does walking a mixed route table. A hook body shared by all
    four classes specialises against the last class it saw and deoptimises on
    the next; the one-model row above cannot see that, this one can.
    """
    set_tenant(index + 1, kind=TenantKind.TENANT, slug=f"t-{index}")
    a = BenchMixinRow.objects.filter()
    b = BenchMixinRowB.objects.filter()
    c = BenchMixinRowC.objects.filter()
    d = BenchMixinRowD.objects.filter()
    params: list[int] = []

    def work(_i: int) -> None:
        for queryset in (a, b, c, d):
            queryset._mixin_cache_key()
            params.clear()
            queryset._collect_mixin_params(params)

    return work


class _StubbedSaveBase(Model):
    """A model base whose ``save`` writes nothing.

    Listed AFTER the timestamp mixin, so the mixin's ``save`` stamps the row and
    hands on to this one, which returns on its first step: the row times the
    stamp and the hand-on, not PostgreSQL.
    """

    class Meta:
        abstract = True

    async def save(self, db=None, *, update_fields=None, _using=None):
        return self


class BenchStampedRow(TimestampMixin, _StubbedSaveBase):
    """A model composed the way every model in the platform composes the mixin."""

    class Meta:
        table = "bench_scaling_stamped_rows"

    id: int = Field(primary_key=True)
    title: str = Field(default="", max_length=80)


def make_timestamp_mixin_save(index: int) -> Callable[[int], None]:
    """``TimestampMixin.save`` — every model's write goes through it.

    Every model in the platform lists the timestamp mixin, so every ``save()``
    a handler runs stamps ``created_at``/``updated_at`` here and then reaches
    whatever follows the mixin in that model's MRO. The row is this thread's
    own, as a saved instance belongs to the request that built it.
    """
    row = BenchStampedRow(id=1 + index, title="bench")
    save = row.save

    def work(_i: int) -> None:
        drive_ready_coroutine(save())

    return work


def make_plain_where_tree(_index: int) -> Callable[[int], None]:
    """The WHERE tree the base queryset builds, on a model with no discriminator.

    Every SELECT, UPDATE, DELETE and COUNT asks the queryset for its WHERE tree
    before it asks the compiled-SQL cache anything, so this call sits under the
    cache-hit rows and under the single-table overlay alike. The queryset is
    this thread's own clone of the manager, carrying no filters, so what the
    row prices is the base walk itself: the partition of aggregate aliases, the
    nullable-column table, the annotation and raw-WHERE collections the clone
    carries forward from the manager, and the root node.
    """
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_save_template_lookup(_index: int) -> Callable[[int], None]:
    """The two write-SQL template lookups ``save()`` runs, and nothing else.

    A ``save()`` of an existing row asks the model's metadata for the UPDATE
    statement that matches its writable columns; a ``save()`` of a new one asks
    for the INSERT statement that matches the column subset the row actually
    supplies. Both are memo tables that belong to the model and are therefore
    shared by every server thread, and after the first write of each shape both
    calls are one read of one of those tables. That read is what this measures —
    no instance, no bind values, no database.

    The INSERT key is built per call the way ``_prepare_insert_values`` builds
    it — ``tuple()`` over a list this thread owns, which is a genuinely new
    tuple, equal to the key the table stores and never the same object. That
    is the probe the real path makes, and it is the one that costs: a
    dictionary compares an equal-but-different key member by member. Calling
    ``tuple()`` on a tuple would hand back the argument itself and measure the
    identity fast path instead.

    The UPDATE key is the metadata's own writable-column tuple, because that is
    the object ``Model._update`` hands the table.
    """
    meta = BenchRow._meta
    own_columns = list(meta.writable_columns)  # this thread's own list

    def work(_i: int) -> None:
        insert_template(meta, tuple(own_columns))
        update_template(meta, meta.writable_columns)

    return work


def _seed(rows: int) -> None:
    """Open a pool, create and fill the table, and warm one cache entry."""

    async def run() -> None:
        # env-boundary: a benchmark points at whatever database the operator
        # gives it; there is no suite locator here.
        url = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
        db = Database(url, max_size=8)
        await db.connect()
        set_db(db)
        configure_query_cache(backend=LocMemCache(max_size=1000), default_ttl=300)
        get_query_cache().enabled = True
        await db.execute(CREATE)
        await db.execute(f"TRUNCATE {TABLE}")
        body = "x" * 200
        for i in range(rows):
            await db.execute(
                f"INSERT INTO {TABLE} (id, title, body, score, ratio, flag) "
                f"VALUES ($1, $2, $3, $4, $5, $6)",
                i,
                f"row-{i}",
                body,
                i,
                i / 7.0,
                i % 2 == 0,
            )
        await get_query_cache().invalidate_all()
        await BenchRow.objects.filter(score__gte=0).order_by("id").all()

    asyncio.run(run())


def _seed_10() -> None:
    _seed(10)


def _seed_100() -> None:
    _seed(100)


def _drop() -> None:
    async def run() -> None:
        # env-boundary: same operator-supplied locator as the seed above.
        url = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
        db = Database(url, max_size=2)
        await db.connect()
        await db.execute(f"DROP TABLE IF EXISTS {TABLE}")
        await db.disconnect()

    asyncio.run(run())


def make_query_cache_hit(_index: int) -> Callable[[int], None]:
    loop = asyncio.new_event_loop()  # this thread's own loop
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends

    async def batch() -> None:
        for _ in range(HIT_BATCH):
            await BenchRow.objects.filter(score__gte=0).order_by("id").all()

    def work(_i: int) -> None:
        loop.run_until_complete(batch())

    return work


def make_query_cache_result_key(index: int) -> Callable[[int], None]:
    """The key a query-cache hit is found under, built from a compiled queryset.

    Per call: the queryset's result plan (its shape, then two lookups keyed by
    the model's pinned prefix and the compiled template) and the key from it —
    the installed manager's version read, the bind values' text and one string.
    The queryset and its bind values are this thread's own; the plan, the
    manager and the version authority are the shared objects a hit reads. No
    database: the key is built for the ``NO_DATABASE`` source, a pinned object
    read the same way a Database's resolved source is.
    """
    queryset = BenchRow.objects.filter(score__gte=index, title=own_str("row")).order_by(
        "id"
    )
    sql, params = queryset._build_select()
    cache = get_query_cache()
    if queryset._result_plan(sql) is None:
        raise RuntimeError("the workload's queryset has no result plan")

    def work(_i: int) -> None:
        plan = queryset._result_plan(sql)
        drive_ready_coroutine(
            cache.make_result_key(plan.prefix, plan.tables, params, NO_DATABASE)
        )

    return work


@register
def _query_cache_result_key() -> ScalingWorkload:
    return ScalingWorkload(
        name="query_cache_result_key",
        area="orm",
        make_work=make_query_cache_result_key,
        description="a query-cache hit's result plan lookup and result key build",
        covers=_CACHE_COVERS,
    )


@register
def _where_compile() -> ScalingWorkload:
    return ScalingWorkload(
        name="where_node_compile",
        area="orm",
        make_work=make_where_compile,
        description="native compile of a four-leaf WHERE tree with an OR group",
        covers=_WHERE_COVERS,
    )


@register
def _model_from_record() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_from_record",
        area="orm",
        make_work=make_model_from_record,
        description="Model.from_record hydrating one row onto a fresh instance",
        covers=_MODEL_COVERS,
    )


def make_model_construct_kwargs(index: int) -> Callable[[int], None]:
    """``Model(**fields)`` — a model with no post-init hook built from keywords.

    Every row a handler creates, every object a seed or a form builds, and
    every hydration that falls back to the constructor goes through the
    specialised ``__init__`` a class with no post-init gets, and from it
    through the one native call that validates the whole instance. The model
    composes ``TimestampMixin`` as every platform model does. The values are
    this thread's own; the class, its compiled specs and its ``__init__`` are
    the shared objects the call touches.
    """
    title = own_str(f"row-{index}")
    model = BenchStampedRow

    def work(_i: int) -> None:
        model(id=7, title=title)

    return work


@register
def _model_construct_kwargs() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_construct_kwargs",
        area="orm",
        make_work=make_model_construct_kwargs,
        description="a TimestampMixin model built from keywords through its fast __init__",
        covers=(*_MODEL_COVERS, "hyperdjango/validation/core/model.py"),
    )


class BenchValidatedRow(TimestampMixin, Model):
    """A model with a field validator: it is built by the Python standard path.

    Every field is natively described, so the native dump answers for it; the
    one ``@field_validator`` is what keeps its construction off the native
    init. Seeds, forms and every hydration of such a model go this way.
    """

    class Meta:
        table = "bench_scaling_validated_rows"

    id: int = Field(primary_key=True)
    title: str = Field(default="", max_length=80)
    score: int = 0

    @field_validator("title")
    @classmethod
    def _strip_title(cls, value: str) -> str:
        return value.strip()


class BenchTone(StrEnum):
    """The enum the standard-path row coerces a field's text to."""

    WARM = "warm"
    COOL = "cool"


class BenchValidatedEnumRow(BaseModel):
    """A standard-path model (a custom validator) with the two field shapes the
    native field plan does not express per field: an enum, and a mutable
    literal default."""

    tone: BenchTone
    tags: list[str] = []
    label: str = ""

    @field_validator("label")
    @classmethod
    def _strip_label(cls, value: str) -> str:
        return value.strip()


pin_class(BenchValidatedEnumRow)


def make_model_validated_construct_enum_default(index: int) -> Callable[[int], None]:
    """``Model(**fields)`` through the standard ``__init__`` with an enum field
    given as its value's text and a list field left to its default."""
    tone = own_str("warm")
    label = own_str(f" row-{index} ")
    model = BenchValidatedEnumRow

    def work(_i: int) -> None:
        model(tone=tone, label=label)

    return work


class BenchContainerRow(BaseModel):
    """A native-path model whose container fields read every element by its
    declared type: an enum list and a Decimal mapping."""

    tones: list[BenchTone]
    prices: dict[str, Decimal] = {}


pin_class(BenchContainerRow)


def make_model_construct_container_fields(index: int) -> Callable[[int], None]:
    """``Model(**fields)`` through the native init with an enum list and a
    Decimal mapping given as text, each element coerced by its type."""
    tones = [own_str("warm"), own_str("cool")]
    prices = {own_str(f"sku-{index}"): own_str("1.50")}
    model = BenchContainerRow

    def work(_i: int) -> None:
        model(tones=tones, prices=prices)

    return work


def make_model_validated_construct(index: int) -> Callable[[int], None]:
    """``Model(**fields)`` for a model with a custom validator.

    The class, its field tables and its validators are what the call shares;
    the values are this thread's own.
    """
    title = own_str(f" row-{index} ")
    model = BenchValidatedRow

    def work(_i: int) -> None:
        model(id=7, title=title, score=3)

    return work


def make_model_validated_construct_dump(index: int) -> Callable[[int], None]:
    """The same construction, then the native ``model_dump`` of the instance.

    A response that builds a validated object and serialises it does exactly
    this. The dump walks the compiled specs over the instance's dictionary.
    """
    title = own_str(f" row-{index} ")
    model = BenchValidatedRow

    def work(_i: int) -> None:
        model(id=7, title=title, score=3).model_dump()

    return work


@register
def _model_validated_construct_enum_default() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_validated_construct_enum_default",
        area="orm",
        make_work=make_model_validated_construct_enum_default,
        description=(
            "a standard-path model built with an enum field from its text and a "
            "list field from its default"
        ),
        covers=(*_MODEL_COVERS, "hyperdjango/validation/core/model.py"),
    )


@register
def _model_construct_container_fields() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_construct_container_fields",
        area="orm",
        make_work=make_model_construct_container_fields,
        description=(
            "a native-path model built with an enum list and a Decimal mapping, "
            "each element coerced by its declared type"
        ),
        covers=(*_MODEL_COVERS, "hyperdjango/validation/core/coercion.py"),
    )


@register
def _model_validated_construct() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_validated_construct",
        area="orm",
        make_work=make_model_validated_construct,
        description="a model with a field validator built through the standard __init__",
        covers=(*_MODEL_COVERS, "hyperdjango/validation/core/model.py"),
    )


@register
def _model_validated_construct_dump() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_validated_construct_dump",
        area="orm",
        make_work=make_model_validated_construct_dump,
        description="a validated model built through the standard __init__, then dumped natively",
        covers=(*_MODEL_COVERS, "hyperdjango/validation/core/model.py"),
    )


@register
def _model_from_partial_record() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_from_partial_record",
        area="orm",
        make_work=make_model_from_partial_record,
        description="Model.from_partial_record hydrating one narrowed row",
        covers=_MODEL_COVERS,
    )


@register
def _model_from_validated_data() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_from_validated_data",
        area="orm",
        make_work=make_model_from_validated_data,
        description="Model.from_validated_data building one row of a bulk insert",
        covers=_MODEL_COVERS,
    )


@register
def _compiled_sql_hit() -> ScalingWorkload:
    return ScalingWorkload(
        name="compiled_sql_cache_hit",
        area="orm",
        make_work=make_compiled_sql_cache_hit,
        description="SELECT compiled off the shared compiled-SQL cache (hit)",
        covers=_QUERY_COVERS,
    )


@register
def _prefetch_group_hydrate() -> ScalingWorkload:
    return ScalingWorkload(
        name="prefetch_group_hydrate",
        area="orm",
        make_work=make_prefetch_group_hydrate,
        description="prefetch_related grouping eight related rows into one batch",
        covers=_QUERY_COVERS,
        ops_per_call=8,
    )


@register
def _model_attr_write() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_attr_write",
        area="orm",
        make_work=make_model_attr_write,
        description="one attribute stored onto a model through BaseModel.__setattr__",
        covers=_WRITE_COVERS,
    )


@register
def _model_attr_write_annotation() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_attr_write_annotation",
        area="orm",
        make_work=make_model_attr_write_annotation,
        description="an annotation alias stored onto a model, the _populate_results shape",
        covers=_WRITE_COVERS,
    )


@register
def _sti_queryset_where_tree() -> ScalingWorkload:
    return ScalingWorkload(
        name="sti_queryset_where_tree",
        area="orm",
        make_work=make_sti_queryset_where_tree,
        description="the discriminator clause an STI model adds to every query it compiles",
        covers=_MODEL_COVERS,
    )


@register
def _sti_mixin_queryset_where_tree() -> ScalingWorkload:
    return ScalingWorkload(
        name="sti_mixin_queryset_where_tree",
        area="orm",
        make_work=make_sti_mixin_queryset_where_tree,
        description="the discriminator composed over a parent's soft-delete queryset",
        covers=_MODEL_COVERS,
    )


@register
def _mixin_queryset_where_tree() -> ScalingWorkload:
    return ScalingWorkload(
        name="mixin_queryset_where_tree",
        area="orm",
        make_work=make_mixin_queryset_where_tree,
        description="the tenant and soft-delete clauses a composed mixin queryset adds per query",
        covers=_MIXIN_COVERS,
    )


@register
def _mixin_queryset_hit_hooks() -> ScalingWorkload:
    return ScalingWorkload(
        name="mixin_queryset_hit_hooks",
        area="orm",
        make_work=make_mixin_queryset_hit_hooks,
        description="the mixin cache-key and bind-value hooks a compiled-SQL cache hit runs",
        covers=_MIXIN_COVERS,
    )


@register
def _mixin_queryset_hit_hooks_many() -> ScalingWorkload:
    return ScalingWorkload(
        name="mixin_queryset_hit_hooks_many",
        area="orm",
        make_work=make_mixin_queryset_hit_hooks_many,
        description="the mixin cache-hit hooks round-robin over four composed queryset classes",
        covers=_MIXIN_COVERS,
        ops_per_call=4,
    )


@register
def _timestamp_mixin_save() -> ScalingWorkload:
    return ScalingWorkload(
        name="timestamp_mixin_save",
        area="orm",
        make_work=make_timestamp_mixin_save,
        description="TimestampMixin.save stamping a row and reaching the model's base save",
        covers=("hyperdjango/mixins.py",),
    )


@register
def _plain_where_tree() -> ScalingWorkload:
    return ScalingWorkload(
        name="plain_where_tree",
        area="orm",
        make_work=make_plain_where_tree,
        description="the base WHERE tree every query compiles, no discriminator",
        covers=_QUERY_COVERS,
    )


@register
def _save_template_lookup() -> ScalingWorkload:
    return ScalingWorkload(
        name="model_save_template_lookup",
        area="orm",
        make_work=make_save_template_lookup,
        description="the INSERT and UPDATE template lookups save() runs per write",
        covers=_MODEL_COVERS,
    )


@register
def _compiled_sql_hit_own_qs() -> ScalingWorkload:
    return ScalingWorkload(
        name="compiled_sql_cache_hit_own_qs",
        area="orm",
        make_work=make_compiled_sql_cache_hit_own_qs,
        description="the same cache hit with the filter chain built per call",
        covers=_QUERY_COVERS,
    )


@register
def _query_cache_hit_10() -> ScalingWorkload:
    return ScalingWorkload(
        name="query_cache_hit_10_rows",
        area="orm",
        make_work=make_query_cache_hit,
        description="query-cache hit returning a 10-row cached result",
        covers=_CACHE_COVERS,
        ops_per_call=HIT_BATCH,
        needs_database=True,
        setup=_seed_10,
    )


@register
def _query_cache_hit_100() -> ScalingWorkload:
    return ScalingWorkload(
        name="query_cache_hit_100_rows",
        area="orm",
        make_work=make_query_cache_hit,
        description="query-cache hit returning a 100-row cached result",
        covers=_CACHE_COVERS,
        ops_per_call=HIT_BATCH,
        needs_database=True,
        setup=_seed_100,
        teardown=_drop,
    )


# ── The parameter bind path ──────────────────────────────────────────────────
#
# What a JSONB write costs before PostgreSQL sees it. The driver's parameter
# encoder turns each Python value into the text the wire protocol carries, and
# a dict is the one shape that needs a whole JSON document built for it — on
# every model save with a dict field, every `update()` with a dict, every array
# of dicts.
#
# The statement is `SELECT $1::jsonb`, not an INSERT, because the subject is
# the bind and not the table: the encoder runs identically either way, and a
# workload that inserts would leave a million rows behind and measure
# autovacuum by the end of the curve. The int row beside the two dict rows is
# the floor — the same driver call, the same round trip, a parameter that needs
# no encoding at all — so the dict rows are read against what the round trip
# itself caps at rather than against a machine's peak.
#
# Each batch ends by handing this thread's pinned connection back. pg.zig pins
# one connection per calling thread and holds it for that thread's lifetime,
# which is right for a server whose workers live for the serve and wrong for a
# harness that starts fresh threads for every point of every pass: nothing
# reclaims those connections, the pool is exhausted partway through the curve,
# and everything after that measures the failure instead. One release per
# sixteen round trips is invisible in the numbers and identical for all three
# rows.

#: Binds awaited per ``work()`` call, so event-loop entry is amortised the same
#: way at every thread count. Reported as operations via ``ops_per_call``.
BIND_BATCH = 16

_DATABASE_COVERS = ("hyperdjango/database.py", "zig/src/db.zig")


#: The one pool the three bind rows share, held here for the life of the
#: process. Opening it per workload is not two pools: the second connect hands
#: back the same deduplicated native handle, and the first Database — by then
#: unreferenced — closes it from under the second, so every bind in the second
#: workload failed with "Database connection unavailable".
_BIND_DB: list[Database] = []


def _bind_pool() -> None:
    """One pool wide enough for the whole curve, before the threads start.

    pg.zig pins a connection per calling thread for that thread's lifetime, so
    a pool smaller than the widest point of the curve would park workers in
    ``pool.acquire`` and measure the queue rather than the encoder.
    """
    if _BIND_DB:
        set_db(_BIND_DB[0])
        return

    async def run() -> None:
        # env-boundary: a benchmark points at whatever database the operator
        # gives it; there is no suite locator here.
        url = os.environ.get("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
        db = Database(url, max_size=48)
        await db.connect()
        _BIND_DB.append(db)
        set_db(db)

    asyncio.run(run())


def make_bind_dict_param(_index: int) -> Callable[[int], None]:
    """One ``execute`` per operation, binding this thread's own six-key dict."""
    loop = asyncio.new_event_loop()  # this thread's own loop
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends
    db = get_db()
    handle = db._pool_handle
    payload = {
        "name": own_str("scaling-row"),
        "kind": own_str("measurement"),
        "count": 7,
        "ratio": 0.5,
        "flag": True,
        "note": own_str("six keys, the shape a row's metadata column carries"),
    }

    async def batch() -> None:
        for _ in range(BIND_BATCH):
            await db.execute("SELECT $1::jsonb", payload)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())
        _db_release_thread_conn(handle)

    return work


def make_bind_dict_array_param(_index: int) -> Callable[[int], None]:
    """The same bind for a list of dicts, which the encoder walks element by
    element."""
    loop = asyncio.new_event_loop()  # this thread's own loop
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends
    db = get_db()
    handle = db._pool_handle
    payload = [
        {"id": i, "label": own_str(f"item-{i}"), "on": i % 2 == 0} for i in range(6)
    ]

    async def batch() -> None:
        for _ in range(BIND_BATCH):
            await db.execute("SELECT $1::jsonb", payload)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())
        _db_release_thread_conn(handle)

    return work


def make_bind_int_param(_index: int) -> Callable[[int], None]:
    """The floor: the same call and the same round trip, binding an int.

    An int is written straight into the parameter buffer as its digits, so
    whatever this row scales at is what the driver and the round trip cap the
    two dict rows at.
    """
    loop = asyncio.new_event_loop()  # this thread's own loop
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends
    db = get_db()
    handle = db._pool_handle
    value = 7

    async def batch() -> None:
        for _ in range(BIND_BATCH):
            await db.execute("SELECT $1::int", value)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())
        _db_release_thread_conn(handle)

    return work


def make_native_execute_floor(_index: int) -> Callable[[int], None]:
    """The host's share of the floor: the driver's own call, nothing around it.

    The same statement, the same int and the same round trip as
    ``db_bind_int_param``, made by calling ``_db_execute(handle, sql, params)``
    directly — no ``Database``, no coroutine, no event loop. Whatever this row
    scales at is what the PostgreSQL backends sharing the host's cores and the
    driver allow; the distance from here to ``db_bind_int_param`` is the
    platform's.
    """
    handle = get_db().pool_handle
    sql = "SELECT $1::int"
    params = tuple([7])  # this thread's own, as a call's *args is

    def work(_i: int) -> None:
        for _ in range(BIND_BATCH):
            _db_execute(handle, sql, params)
        _db_release_thread_conn(handle)

    return work


@register
def _native_execute_floor() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_native_execute_floor",
        area="orm",
        make_work=make_native_execute_floor,
        description="the driver's _db_execute binding one int, with no Database in front",
        reference=(
            "db_bind_int_param's split: the driver alone, which puts the round-trip "
            "floor in the driver, the round trip and the server sharing the host"
        ),
        covers=("zig/src/db.zig",),
        ops_per_call=BIND_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _bind_dict_param() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_bind_dict_param",
        area="orm",
        make_work=make_bind_dict_param,
        description="a six-key dict encoded as a JSONB parameter and bound",
        covers=_DATABASE_COVERS,
        ops_per_call=BIND_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _bind_dict_array_param() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_bind_dict_array_param",
        area="orm",
        make_work=make_bind_dict_array_param,
        description="a six-element list of dicts encoded as a JSONB parameter",
        covers=_DATABASE_COVERS,
        ops_per_call=BIND_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _bind_int_param() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_bind_int_param",
        area="orm",
        make_work=make_bind_int_param,
        description="the round-trip floor: the same execute binding one int",
        covers=_DATABASE_COVERS,
        ops_per_call=BIND_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


# ── The result path: decoding a column into a Python object ─────────────────
#
# The mirror of the three rows above. The bind rows measure what the driver
# does to a parameter on the way out; these measure what it does to a value on
# the way back, which is the side that runs per ROW as well as per column and
# is therefore multiplied by the size of an answer rather than paid once for it.
#
# Three columns, chosen because they are the ones whose Python object the
# decoder builds by CALLING something: an INET value through
# `ipaddress.ip_address`, a UUID value through `uuid.UUID`, a TIMETZ value
# through `datetime.timezone`, `timedelta` and `time`. Every other column type
# is a scalar the driver constructs directly or a string it copies. Resolving
# those callables per value — a module import and an attribute read each time —
# is what these rows were added to hold still; what the UUID row was added to
# hold still is the interpreter-level constructor BEHIND the callable, which
# reaches its own module's shared objects on every value.
#
# One operation is one round trip, the same unit as the bind rows, so
# `db_bind_int_param` reads as the floor for these as well: it is the identical
# call over the identical socket with nothing to decode.

#: Values decoded per round trip. Large enough that the decode is a real share
#: of the round trip, small enough that the result set stays a few kilobytes.
DECODE_ROWS = 50

#: Round trips per ``work()`` call, matching the bind rows so event-loop entry
#: is amortised identically on both sides of the driver.
DECODE_BATCH = BIND_BATCH

#: One INET value per row, generated server-side so the workload seeds no table
#: and leaves nothing behind. The series walks the address space so consecutive
#: values differ, the way a real column's do.
_INET_SQL = (
    f"SELECT ('10.0.0.0'::inet + g) AS addr FROM generate_series(1, {DECODE_ROWS}) AS g"
)

#: One CIDR value per row — the same address series carrying a prefix length,
#: which is the other half of the INET/CIDR decoder and the half that builds a
#: network rather than an address.
_CIDR_SQL = (
    "SELECT set_masklen(('10.0.0.0'::inet + (g * 256))::cidr, 24) AS net "
    f"FROM generate_series(1, {DECODE_ROWS}) AS g"
)

#: One UUID value per row, each distinct, derived server-side so the workload
#: seeds no table either. ``md5(text)`` is thirty-two hex digits PostgreSQL
#: casts straight to a UUID, which makes every row's sixteen bytes different
#: without making them differ between passes.
_UUID_SQL = (
    f"SELECT md5(g::text)::uuid AS u FROM generate_series(1, {DECODE_ROWS}) AS g"
)

#: The shape of an ordinary row: an integer, a string and a boolean, which is
#: what nearly every result set in the platform is made of. The decode rows
#: either side of it measure one expensive column type each; this one measures
#: the per-column machinery itself, which every query pays whatever its types.
_PLAIN_ROW_SQL = (
    "SELECT g AS n, 'row ' || g::text AS label, (g % 2 = 0) AS flag "
    f"FROM generate_series(1, {DECODE_ROWS}) AS g"
)

#: One TIMETZ value per row, each a distinct time of day so nothing about the
#: decode can be shared between rows.
_TIMETZ_SQL = (
    "SELECT (('00:00:00+02'::timetz) + (g * interval '1 second')) AS t "
    f"FROM generate_series(1, {DECODE_ROWS}) AS g"
)

#: The TIMETZ row's twin: the same server-side expression, rendered to text by
#: the server, so the client builds a ``str`` per value and no ``time``. The
#: pair splits the TIMETZ row's cap between the server's per-row arithmetic
#: (both read alike) and the client's decode (the twin reads higher).
_TIMETZ_TEXT_SQL = (
    "SELECT ((('00:00:00+02'::timetz) + (g * interval '1 second')))::text AS t "
    f"FROM generate_series(1, {DECODE_ROWS}) AS g"
)


def _make_decode(sql: str) -> Callable[[int], None]:
    """A thread's decode loop: its own event loop, its own pinned connection."""
    loop = asyncio.new_event_loop()  # this thread's own loop
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends
    db = get_db()
    handle = db._pool_handle

    async def batch() -> None:
        for _ in range(DECODE_BATCH):
            await db.query(sql)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())
        # The discipline the bind rows keep: pg.zig pins one connection to each
        # calling thread for that thread's lifetime, and a harness that starts
        # fresh threads for every point of every pass would otherwise exhaust
        # the pool partway through the curve and measure the failure.
        _db_release_thread_conn(handle)

    return work


def make_decode_inet_column(_index: int) -> Callable[[int], None]:
    """Fifty INET values per round trip, each built by ``ipaddress``."""
    return _make_decode(_INET_SQL)


def make_decode_cidr_column(_index: int) -> Callable[[int], None]:
    """Fifty CIDR values per round trip, each built by ``ipaddress``."""
    return _make_decode(_CIDR_SQL)


def make_decode_uuid_column(_index: int) -> Callable[[int], None]:
    """Fifty UUID values per round trip, each built by ``uuid``."""
    return _make_decode(_UUID_SQL)


def make_decode_timetz_column(_index: int) -> Callable[[int], None]:
    """Fifty TIMETZ values per round trip, each built by ``datetime``."""
    return _make_decode(_TIMETZ_SQL)


def make_decode_timetz_as_text(_index: int) -> Callable[[int], None]:
    """The TIMETZ row's server work with a text decode on the client."""
    return _make_decode(_TIMETZ_TEXT_SQL)


def make_decode_plain_row(_index: int) -> Callable[[int], None]:
    """Fifty three-column rows per round trip — int, text and bool."""
    return _make_decode(_PLAIN_ROW_SQL)


def make_query_json_plain_row(_index: int) -> Callable[[int], None]:
    """The same fifty rows rendered to one JSON document in Zig.

    ``_db_query_json`` looks the statement's key fragments up in a cache every
    thread shares and renders every row from them after the lookup, so this row
    holds still what that lookup and that render cost at width.
    """
    loop = asyncio.new_event_loop()  # this thread's own loop
    at_thread_end(loop.close)  # closed here, on its own thread, when the point ends
    db = get_db()
    handle = db._pool_handle

    async def batch() -> None:
        for _ in range(DECODE_BATCH):
            await db.query_json(_PLAIN_ROW_SQL)

    def work(_i: int) -> None:
        loop.run_until_complete(batch())
        _db_release_thread_conn(handle)

    return work


@register
def _decode_inet_column() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_decode_inet_column",
        area="orm",
        make_work=make_decode_inet_column,
        description=f"{DECODE_ROWS} INET values decoded into ipaddress objects",
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _decode_cidr_column() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_decode_cidr_column",
        area="orm",
        make_work=make_decode_cidr_column,
        description=f"{DECODE_ROWS} CIDR values decoded into ipaddress networks",
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _decode_uuid_column() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_decode_uuid_column",
        area="orm",
        make_work=make_decode_uuid_column,
        description=f"{DECODE_ROWS} UUID values decoded into uuid.UUID objects",
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _decode_timetz_column() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_decode_timetz_column",
        area="orm",
        make_work=make_decode_timetz_column,
        description=f"{DECODE_ROWS} TIMETZ values decoded into datetime.time",
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _decode_timetz_as_text() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_decode_timetz_as_text",
        area="orm",
        make_work=make_decode_timetz_as_text,
        description=(
            f"{DECODE_ROWS} TIMETZ expressions rendered to text by the server — "
            "the TIMETZ row's server work without its client decode"
        ),
        reference=(
            "the TIMETZ row's twin: the same server work with a text decode, "
            "which splits that row's cap between the server and the decoder"
        ),
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _query_json_plain_row() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_query_json_plain_row",
        area="orm",
        make_work=make_query_json_plain_row,
        description=f"{DECODE_ROWS} ordinary int/text/bool rows rendered as one JSON document",
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _decode_plain_row() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_decode_plain_row",
        area="orm",
        make_work=make_decode_plain_row,
        description=f"{DECODE_ROWS} ordinary int/text/bool rows decoded into tuples",
        covers=_DATABASE_COVERS,
        ops_per_call=DECODE_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


#: Identifiers validated per ``work()`` call — the shape of one ``order_by``
#: with a handful of tokens repeated over a page of aliases, so a call is long
#: enough to be a measurement and the count is what ``ops_per_call`` reports.
IDENT_BATCH = 64


def make_validate_identifier(_index: int) -> Callable[[int], None]:
    """Validate a per-thread batch of ordinary column-shaped identifiers.

    Each thread owns its strings (``own_str`` builds them; the interned literal
    would be one shared object every thread references). What is shared is only
    what the validator reaches on its own: its kind set, its length bound, and
    whatever the grammar check allocates.
    """
    names = [own_str(f"author_id_{i:02d}") for i in range(IDENT_BATCH)]
    validate = validate_identifier

    def work(_i: int) -> None:
        for name in names:
            validate(name, kind="column", source="bench")

    return work


@register
def _validate_identifier() -> ScalingWorkload:
    return ScalingWorkload(
        name="sql_identifier_validate",
        area="orm",
        make_work=make_validate_identifier,
        description="validate_identifier() on an owned column name, the order_by/annotate token check",
        covers=_IDENT_COVERS,
        ops_per_call=IDENT_BATCH,
    )


def make_filter_compile_expression_rhs(_index: int) -> Callable[[int], None]:
    """``resolve_lookup_node("score__lt", F(...))`` — one filter leaf compiled.

    The leaf a compiled-SQL cache MISS pays for, and the one shape of leaf
    that asks what its value IS: the filter compiler tests every right-hand
    side against the expression base class and against ``Subquery`` before it
    binds a parameter, and an ``F()`` on the right then goes through the
    inline renderer. Those three tests used to reach the expression module
    through an import statement inside each function; the classes are now
    named at the top of the compiler's own module.

    The column name is this thread's own so the identifier validation is not
    reading a shared string; the ``F`` is built per thread for the same
    reason.
    """
    resolve = resolve_lookup_node
    key = own_str("score__lt")
    value = F(own_str("reorder_level"))

    def work(_i: int) -> None:
        resolve(key, value)

    return work


@register
def _filter_compile_expression_rhs() -> ScalingWorkload:
    return ScalingWorkload(
        name="filter_compile_expression_rhs",
        area="orm",
        make_work=make_filter_compile_expression_rhs,
        description="one filter leaf with an F() right-hand side, compiled",
        covers=("hyperdjango/lookups.py", "hyperdjango/exprcore.py"),
    )


# ── The transaction-depth read every query asks ─────────────────────────────
#
# Before a query decides whether to run inline, `_run_op` asks whether a
# framework transaction is open on this thread for this database, and so does
# every subsystem that must defer work until COMMIT, through
# `Database.in_transaction()`. The depth it reads is per instance AND per
# thread, and it is reached through the ONE Database the process shares — so
# the question is whether reaching one thread's own depth through a shared
# object scales. First measured by
# `scripts/bench_thread_owned_state_scaling.py`, where it went backwards: 0.5x
# at twenty-four threads.

#: One Database for every thread, as a served process has, and pinned as the
#: served one is when ``set_db``/``get_db`` installs it (it owns no connection
#: itself — see ``Database.pin_process_lifetime``). Built through ``__new__``:
#: opening a pool is not the subject, and a round trip would be the whole
#: measurement. ``_tx_depth`` gives this shape of instance its key on first
#: touch. Pinned directly rather than installed, so the bind rows' database
#: stays the process's.
_TX_DB = Database.__new__(Database)
_TX_DB.pin_process_lifetime()


def make_tx_depth(_index: int) -> Callable[[int], None]:
    """A transaction open on this thread, asked the question a query asks."""
    db = _TX_DB
    db._tx_depth.depth = 1
    in_transaction = db.in_transaction

    def work(_i: int) -> None:
        in_transaction()

    return work


@register
def _tx_depth() -> ScalingWorkload:
    return ScalingWorkload(
        name="tx_depth",
        area="orm",
        make_work=make_tx_depth,
        description=(
            "Database.in_transaction() on the shared Database with this "
            "thread's transaction open"
        ),
        covers=("hyperdjango/database.py",),
    )


#: The ordering a keyset paginator declares: one class attribute every request
#: of that listing passes, shared as it is in an application.
_KEYSET_ORDERING = ("-score",)


def make_keyset_page_binding(index: int) -> Callable[[int], None]:
    """The work a keyset page does around its query: the listing it pages
    (sort keys, scope, fingerprint), one cursor decoded and one minted."""
    rows = BenchRow.objects
    ordering = _KEYSET_ORDERING
    source = own_str("keyset_page ordering")
    listing = keyset_listing(rows, ordering, source)
    token = encode_cursor(
        "next", (100 + index, 5_000 + index), fingerprint=listing.fingerprint
    )
    boundary = (101 + index, 5_001 + index)

    def work(_i: int) -> None:
        found = keyset_listing(rows, ordering, source)
        decode_cursor(token, fingerprint=found.fingerprint)
        encode_cursor("next", boundary, fingerprint=found.fingerprint)

    return work


@register
def _keyset_page_binding() -> ScalingWorkload:
    return ScalingWorkload(
        name="keyset_page_binding",
        area="orm",
        make_work=make_keyset_page_binding,
        description=(
            "keyset_listing + decode_cursor + encode_cursor: a keyset page's "
            "work around its query, on a shared ordering"
        ),
        covers=("hyperdjango/keyset.py",),
    )


#: Statements per call of the offload twins: enough that a call is mostly
#: round trips and hand-offs, not the loop's run_until_complete.
OFFLOAD_BATCH = 16


def _make_offload(*, own_offloader: bool) -> Callable[[int], Callable[[int], None]]:
    """A multiplexing loop per thread issuing ``SELECT 1`` one after another:
    every statement leaves the loop for an offload thread and comes back.

    ``own_offloader`` False is the process's shared DB offloader (the
    WebSocket loop pool's path); True is a ``BlockingOffloader`` of the
    loop's own (the job fleet's path). Measured 2026-11-04 before the shared
    path left run_in_executor: shared 65% / 61% of control at 8 / 24 threads
    against the own offloader's 85% / 68%; after, both 65% at 8 threads.
    """

    def make(index: int) -> Callable[[int], None]:
        loop = asyncio.new_event_loop()
        offloader = (
            BlockingOffloader(threads=2, name=f"scale-offload-{index}")
            if own_offloader
            else None
        )
        if offloader is not None:
            at_thread_end(offloader.close)
        # registered last, so closed first: the loop, then the threads it used
        at_thread_end(loop.close)
        mark_loop_multiplexing(loop, offloader=offloader)
        db = get_db()
        sql = "SELECT 1"

        async def batch() -> None:
            for _ in range(OFFLOAD_BATCH):
                await db.query_val(sql)

        def work(_i: int) -> None:
            loop.run_until_complete(batch())

        return work

    return make


@register
def _db_offload_shared() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_offload_shared",
        area="orm",
        make_work=_make_offload(own_offloader=False),
        description="SELECT 1 from a multiplexing loop through the shared DB offloader",
        covers=("hyperdjango/database.py",),
        ops_per_call=OFFLOAD_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )


@register
def _db_offload_own() -> ScalingWorkload:
    return ScalingWorkload(
        name="db_offload_own",
        area="orm",
        make_work=_make_offload(own_offloader=True),
        description="SELECT 1 from a multiplexing loop through its own BlockingOffloader",
        covers=("hyperdjango/database.py", "hyperdjango/threadstart.py"),
        ops_per_call=OFFLOAD_BATCH,
        needs_database=True,
        setup=_bind_pool,
    )
