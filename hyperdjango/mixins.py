"""
Production data pattern mixins for Model.

Abstract model mixins that add common production patterns:

- TimestampMixin: created_at/updated_at auto-managed fields
- SoftDeleteMixin: is_deleted flag + deleted_at, auto-filtered QuerySet
- OwnershipMixin: created_by/updated_by user tracking
- VersionedMixin: versioned rows, every change keeps the superseded version

Usage:
    from hyperdjango import Model, Field
    from hyperdjango.mixins import TimestampMixin, SoftDeleteMixin

    class Article(TimestampMixin, SoftDeleteMixin, Model):
        class Meta:
            table = "articles"

        id: int = Field(primary_key=True, auto=True)
        title: str = Field()

    # TimestampMixin auto-sets created_at on INSERT, updated_at on every save
    article = Article(title="Hello")
    await article.save()
    print(article.created_at)  # set automatically
    print(article.updated_at)  # set automatically

    # SoftDeleteMixin: .delete() sets is_deleted=True instead of DELETE
    await article.delete()                # soft delete
    await article.hard_delete()           # actual DELETE
    articles = await Article.objects.all()  # excludes soft-deleted
    all_articles = await Article.objects.with_deleted().all()  # includes deleted

    # OwnershipMixin: tracks who created/modified
    article = Article(title="Hello")
    await article.save_as(user)  # sets created_by/updated_by

    # VersionedMixin: every change keeps the version it replaced
    article = VersionedArticle(title="v1")
    await article.save()  # version=1
    article.title = "v2"
    await article.save()  # version=2 (same row and key; v1 kept as history)
    await VersionedArticle.objects.filter(id=article.id).update(title="v3")
    # version=3, v2 kept as history — the set-based verb versions too
"""

import contextlib
from collections.abc import Collection
from datetime import datetime

# The native UTC clock rather than `datetime.now(UTC)`. Both produce the same
# aware datetime, but `datetime.now` reaches libc's calendar conversion, which
# holds a process-global mutex: measured at 6.56 Mops/sec on one thread and 2.25
# on twenty-four, so extra workers subtract throughput rather than adding it.
# Every model in this framework carries TimestampMixin and every INSERT and
# UPDATE reads the clock once, which makes this the hottest instance of that
# call anywhere in the platform. See scripts/bench_time_ops.py.
from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.expressions import Expression, F
from hyperdjango.immortal import immortal
from hyperdjango.models import (
    DatabaseDefault,
    Field,
    Index,
    Model,
    TableMeta,
    _resolve_instance_db,
)
from hyperdjango.mrobind import (
    PerClassHooks,
    bind_mro_successors,
    compile_hooks_per_class,
    register_per_class_hooks,
)
from hyperdjango.multi_db import get_connections
from hyperdjango.query import QuerySet, StaleObjectError
from hyperdjango.query_cache import get_query_cache, invalidate_or_defer
from hyperdjango.signals import (
    post_delete,
    post_save,
    pre_delete,
    pre_save,
)
from hyperdjango.sqlident import qi
from hyperdjango.validation.core.model import owned_store
from hyperdjango.where import BindValue, WhereNode

# ---------------------------------------------------------------------------
# TimestampMixin
# ---------------------------------------------------------------------------


class TimestampMixin(Model):
    """Adds created_at and updated_at fields, auto-managed on save().

    created_at: Set on first save (INSERT), never changed after.
    updated_at: Set on every save (INSERT and UPDATE).

    Both columns also carry a database-side ``now()``, so a row written by a
    statement that does not name them — a raw INSERT, a multi-row
    ``SELECT ... FROM unnest(...)``, a batched upsert, a repair — is stamped by
    PostgreSQL rather than left holding NULLs. Those writers are common enough
    across this platform that without it the columns answer "when was this row
    written" only for the rows that happened to go through ``save()``. The
    Python side is unchanged: ``save()`` sets both before the write, so the ORM
    path still supplies the values and the default never fires for it.
    """

    class Meta:
        abstract = True

    created_at: datetime | None = Field(
        default=None, db_default=DatabaseDefault("now()")
    )
    updated_at: datetime | None = Field(
        default=None, db_default=DatabaseDefault("now()")
    )

    def _stamp_managed_columns(self) -> None:
        """Set ``created_at`` on the first write and ``updated_at`` on every one.

        Both take the SAME clock read, so a row that has only ever been
        inserted carries two equal timestamps rather than two a few hundred
        nanoseconds apart.

        This is the one definition of what stamping a row means, and it has two
        callers: ``save()`` below, and ``QuerySet.bulk_create``, which writes
        rows without going through ``save()`` at all. Both reaching the same
        method is what makes a bulk-created row indistinguishable from a
        ``.save()`` row in both columns; until it existed, a bulk insert sent an
        explicit NULL for each.
        """
        now = utc_now()
        created = self.created_at
        # Unset is None: every constructor stores the declared default (None)
        # for a column the caller omitted.
        stamp_created = created is None
        cls = type(self)
        if cls.__dhi_model_frozen__:
            # These two columns belong to the mixin rather than to the caller,
            # so a model that refuses a caller's assignments is still stamped,
            # through the route the framework owns for exactly that.
            store = owned_store(cls)
            if stamp_created:
                store(self, "created_at", now)
            store(self, "updated_at", now)
            return
        # Every other model takes a plain assignment — the route
        # ``owned_store`` would hand back here is the builtin ``setattr``,
        # which is the same store reached through a call on a shared builtin,
        # and a class that validates on assignment is entered either way.
        if stamp_created:
            self.created_at = now
        self.updated_at = now

    def _stamp_partial_update(self, named: frozenset[str]) -> tuple[str, ...]:
        """Move ``updated_at`` when a named subset of an existing row is written.

        ``created_at`` deliberately stays where it is: the row was created
        once, and a partial update is not that moment. ``updated_at`` moves,
        because a row whose contents changed while its "last changed" column
        did not is a row that lies to everything downstream that reads the
        column — incremental sync, cache keys, "what moved since" queries,
        conditional responses.

        A caller who names ``updated_at`` among the fields it is writing is
        stating the value on purpose — a backfill, a restore, an import that
        carries its own timestamps — so the stamp stands down rather than
        overwriting it.
        """
        if "updated_at" in named:
            return ()
        owned_store(type(self))(self, "updated_at", utc_now())
        return ("updated_at",)

    @classmethod
    def _stamp_set_based_update(cls, named: Collection[str]) -> dict[str, datetime]:
        """``updated_at`` for a set-based UPDATE, unless the caller names it.

        Every write of a row's contents moves its "last changed" column —
        ``save()``, ``bulk_update`` and the set-based ``update()`` alike —
        because a row that changed while ``updated_at`` stood still lies to
        everything that reads the column. A caller that means the timestamp
        to stay (a counter that is not a content change, a backfill) says so
        by naming it: ``update(hits=F("hits") + 1, updated_at=F("updated_at"))``.
        """
        if "updated_at" in named:
            return {}
        return {"updated_at": utc_now()}

    def __init_subclass__(cls, **kwargs):
        # Every model lists this mixin and every write runs its ``save``, so the
        # ``save`` that follows it in each model's MRO is resolved here, once,
        # rather than through a zero-argument ``super()`` whose ``__class__``
        # cell every thread would load per write. See
        # :func:`hyperdjango.mrobind.bind_mro_successors`.
        super().__init_subclass__(**kwargs)
        bind_mro_successors(cls, TimestampMixin, ("save",))
        compile_hooks_per_class(cls)

    async def save(self, db=None, *, update_fields=None, _using=None):
        """Save with automatic timestamp management.

        ``_using`` mirrors the base ``Model.save`` signature so a QuerySet that
        constructs-then-saves (``create``/``get_or_create``/``update_or_create``
        forward ``_using=self._using``) keeps its bound connection on timestamped
        models; dropping it here made ``get_or_create`` raise on any model that
        mixes in ``TimestampMixin``.
        """
        self._stamp_managed_columns()
        return await type(self)._TimestampMixin_next_save(
            self, db=db, update_fields=update_fields, _using=_using
        )


# Every model lists the timestamp mixin, so its ``save`` body above is one code
# object shared by every model class in the program, and the class it reads its
# successor off differs per model — a handler that writes two kinds of row
# makes that load see two classes. Each model therefore gets its own copy,
# compiled over a namespace in which the successor is a global. See
# :func:`hyperdjango.mrobind.compile_hooks_per_class`.
register_per_class_hooks(
    PerClassHooks(
        owner=TimestampMixin,
        sources={
            "save": (
                "async def save(self, db=None, *, update_fields=None, _using=None):\n"
                "    self._stamp_managed_columns()\n"
                "    return await _next(self, db=db, update_fields=update_fields, _using=_using)\n"
            ),
        },
        namespace={},
        peers={},
    )
)


# ---------------------------------------------------------------------------
# SoftDeleteMixin
# ---------------------------------------------------------------------------


#: The queryset hooks a mixin queryset overrides and that run per query: the
#: two every chain step runs (``_clone`` builds the next queryset through
#: ``__init__``), the WHERE tree a compile builds, and the two the
#: compiled-SQL cache's hit path asks for instead of building it.
QUERYSET_MIXIN_HOOKS: tuple[str, ...] = (
    "__init__",
    "_clone",
    "_build_where_tree",
    "_mixin_cache_key",
    "_collect_mixin_params",
)

#: The soft-delete and versioned clauses, their identifier quoted once here
#: rather than per query. ``qi`` answers from a memo that is bounded and may be
#: cleared, so the quoted strings it stores are ordinary objects every thread
#: takes a reference to on every call; a clause whose column never changes is a
#: process-lifetime constant, and pinned as one.
_NOT_DELETED_CLAUSE: str = immortal(qi("is_deleted") + " = FALSE")
_CURRENT_VERSION_CLAUSE: str = immortal(qi("is_current") + " = TRUE")


class SoftDeleteQuerySet(QuerySet):
    """QuerySet that auto-excludes soft-deleted rows.

    Every hook below reaches the implementation that follows this class in the
    MRO through a class attribute bound when the class was created, never
    through a zero-argument ``super()``: that compiles to a ``__class__``
    closure cell, one object every thread in the process shares and loads per
    call, and these hooks run on every query a soft-deleted model compiles.
    The successor cannot be named statically either — it is whatever the model
    composed after this mixin: another mixin's hook, a single-table
    discriminator layer, or ``QuerySet``'s. ``__init_subclass__`` binds it on
    every composed class, where the MRO is final, and the module binds it once
    on this class for a model that lists only this mixin. See
    :func:`hyperdjango.mrobind.bind_mro_successors`.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        bind_mro_successors(cls, SoftDeleteQuerySet, QUERYSET_MIXIN_HOOKS)
        compile_hooks_per_class(cls)

    def __init__(self, *args, include_deleted=False, **kwargs):
        type(self)._SoftDeleteQuerySet_next_init(self, *args, **kwargs)
        self._include_deleted = include_deleted

    def _clone(self, **kwargs):
        qs = type(self)._SoftDeleteQuerySet_next_clone(self, **kwargs)
        qs._include_deleted = self._include_deleted
        return qs

    def with_deleted(self):
        """Include soft-deleted rows in results."""
        qs = self._clone()
        qs._include_deleted = True
        return qs

    def only_deleted(self):
        """Return only soft-deleted rows."""
        return self.with_deleted().filter(is_deleted=True)

    async def delete(self) -> int:
        """Soft-delete every matching live row; returns how many moved.

        A soft-delete model's rows are removed by marking them, whichever door
        the caller uses: ``instance.delete()`` always did, and the set-based
        ``Model.objects.filter(...).delete()`` physically removed the rows,
        losing exactly the history the mixin exists to keep. The UPDATE is
        conditional on ``is_deleted = FALSE``, so a row already deleted keeps
        its original ``deleted_at``. ``hard_delete()`` is the explicit DELETE.
        """
        now = utc_now()
        values: dict[str, bool | datetime] = {"is_deleted": True, "deleted_at": now}
        if "updated_at" in self._model._meta.column_names:
            values["updated_at"] = now
        # The queryset's own update(): a set-based UPDATE of the live rows this
        # queryset matches, validated and cache-invalidated like any other —
        # and on a versioned model the versioned one, so a soft delete keeps
        # the version it replaces like every other change does.
        live = self.with_deleted().filter(is_deleted=False)
        return await live.update(**values)

    async def hard_delete(self) -> int:
        """Physically DELETE every matching row, soft-deleted ones included
        when the queryset was widened with ``with_deleted()``."""
        return await QuerySet.delete(self)

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        """Add is_deleted=FALSE filter as a WhereNode child."""
        root = type(self)._SoftDeleteQuerySet_next_build_where_tree(
            self, table_alias, join_aliases
        )
        if not self._include_deleted:
            template = (
                f"{qi(table_alias)}.{_NOT_DELETED_CLAUSE}"
                if table_alias
                else _NOT_DELETED_CLAUSE
            )
            root.children.append(WhereNode(template=template))
        return root

    def _mixin_cache_key(self):
        successor = type(self)._SoftDeleteQuerySet_next_mixin_cache_key
        return ("sd", self._include_deleted) + successor(self)

    # No _collect_mixin_params override — is_deleted=FALSE has no bind params


bind_mro_successors(SoftDeleteQuerySet, SoftDeleteQuerySet, QUERYSET_MIXIN_HOOKS)

# The bodies above are shared by every queryset class the mixin is composed
# into, and ``type(self)`` in them reads a different class per composition: a
# request that queries several soft-deleted models hands that load several
# classes in turn, and it stops specialising. Each composed class compiles its
# own copy of each hook from the text below — the same statements, the
# successor a global in a pinned namespace — so no load in it reads the class.
# See :func:`hyperdjango.mrobind.compile_hooks_per_class`.
register_per_class_hooks(
    PerClassHooks(
        owner=SoftDeleteQuerySet,
        sources={
            "__init__": (
                "def __init__(self, *args, include_deleted=False, **kwargs):\n"
                "    _next(self, *args, **kwargs)\n"
                "    self._include_deleted = include_deleted\n"
            ),
            "_clone": (
                "def _clone(self, **kwargs):\n"
                "    qs = _next(self, **kwargs)\n"
                "    qs._include_deleted = self._include_deleted\n"
                "    return qs\n"
            ),
            "_build_where_tree": (
                "def _build_where_tree(self, table_alias=None, join_aliases=None):\n"
                "    root = _next(self, table_alias, join_aliases)\n"
                "    if not self._include_deleted:\n"
                "        template = (\n"
                "            f'{qi(table_alias)}.{_NOT_DELETED_CLAUSE}'\n"
                "            if table_alias\n"
                "            else _NOT_DELETED_CLAUSE\n"
                "        )\n"
                "        root.children.append(WhereNode(template=template))\n"
                "    return root\n"
            ),
            "_mixin_cache_key": (
                "def _mixin_cache_key(self):\n"
                "    return ('sd', self._include_deleted) + _next(self)\n"
            ),
        },
        namespace={
            "qi": qi,
            "WhereNode": WhereNode,
            "_NOT_DELETED_CLAUSE": _NOT_DELETED_CLAUSE,
        },
        peers={},
    )
)


class SoftDeleteMixin(Model):
    """Adds soft-delete: .delete() marks as deleted instead of removing.

    Auto-filtered: QuerySet.all() excludes soft-deleted rows by default.
    Use .with_deleted() to include them, .only_deleted() for just deleted.
    Use .hard_delete() for actual database DELETE.
    """

    class Meta:
        abstract = True

    _queryset_class = SoftDeleteQuerySet

    # The mixin's own state, moved by delete()/restore() (editable=False: no
    # form, serializer or admin page assigns it).
    is_deleted: bool = Field(default=False, editable=False)
    deleted_at: datetime | None = Field(default=None, editable=False)

    async def delete(self, db=None) -> int:
        """Soft delete: set is_deleted=True and deleted_at, if not already deleted.

        The UPDATE carries ``is_deleted = FALSE`` in its WHERE, so it moves
        the row only out of the live state: deleting a row that is already
        deleted (twice in a row, or racing another request) changes nothing —
        its original ``deleted_at`` stays — and ``post_delete`` fires only for
        the call that actually deleted it. Returns how many rows moved (0/1).
        ``updated_at`` moves with the write, like any change of the row.
        """
        if db is None:
            # Route to the model's bound DB (Meta.database) / router — the same
            # connection base Model.save/_resolve_instance_db picks — never the
            # bare global default, which for a routed model would land the write
            # (or a read-your-writes lookup) on the wrong database.
            db = _resolve_instance_db(type(self), for_write=True)

        await pre_delete.send(sender=type(self), instance=self)
        moved = await self._soft_state_write(db, deleted=True)
        if not moved:
            return 0

        # Announced once the soft-delete is visible — now, or after the COMMIT
        # of the caller's transaction; robust, so a failing receiver cannot
        # abort it, and logged loudly.
        await post_delete.send_after_commit(type(self), db=db, instance=self, using=db)
        return moved

    async def _soft_state_write(self, db, *, deleted: bool) -> int:
        """Move this row between live and soft-deleted, only from the other state.

        One conditional UPDATE keyed by the full primary key (composite keys
        included) with the expected state in the WHERE; the instance takes the
        new state only when the row did. On a versioned model the row is its
        current version and the move is a change like any other: the version
        rises and the one it replaced is kept (:func:`superseding_statement`).
        """
        meta = self._meta
        versioned = isinstance(self, VersionedMixin)
        now = utc_now()
        stamped = self._stamp_partial_update(frozenset({"is_deleted", "deleted_at"}))
        sets = [f"{qi('is_deleted')} = $1", f"{qi('deleted_at')} = $2"]
        params: list = [deleted, now if deleted else None]
        for col in stamped:
            params.append(
                # dynamic-attr: the managed column the partial-update stamp just set, named at runtime
                getattr(self, col)
            )
            sets.append(f"{qi(col)} = ${len(params)}")
        params.append(not deleted)
        expect = f"{qi('is_deleted')} = ${len(params)}"
        # The key and, on a scoped (tenant) table, the scope the row must be in.
        where = meta.row_where_clause(start_param=len(params) + 1)
        params.extend(self._row_bind_values(meta))
        if not versioned:
            moved = await db.execute(
                f"UPDATE {qi(meta.table)} SET {', '.join(sets)} "
                f"WHERE {where} AND {expect}",
                *params,
            )
        else:
            sets.append(_VERSION_BUMP)
            moved = await db.query_val(
                superseding_statement(
                    meta,
                    f"UPDATE {qi(meta.table)} SET {', '.join(sets)} "
                    f"WHERE {where} AND {expect} AND {_CURRENT_VERSION_CLAUSE}",
                    None,
                ),
                *params,
            )
        if moved:
            # The two columns this mixin owns, written by the mixin.
            store = owned_store(type(self))
            store(self, "is_deleted", deleted)
            store(self, "deleted_at", params[1])
            if versioned:
                store(self, "version", self.version + 1)
        return moved

    async def hard_delete(self, db=None) -> int:
        """Permanent delete: actually removes the row from the database.

        The base ``Model.delete``: the full primary key, ``pre_delete`` /
        ``post_delete`` (so the query cache is invalidated), and the signal
        only when a row was actually removed.
        """
        return await Model.delete(self, db)

    async def restore(self, db=None) -> int:
        """Restore a soft-deleted row. Returns 1 if it was deleted, else 0.

        ``post_save`` fires for the row that came back — a restored row is a
        changed row, and the query cache must forget lists that excluded it.
        """
        if db is None:
            # Route to the model's bound DB (Meta.database) / router — the same
            # connection base Model.save/_resolve_instance_db picks — never the
            # bare global default, which for a routed model would land the write
            # (or a read-your-writes lookup) on the wrong database.
            db = _resolve_instance_db(type(self), for_write=True)

        moved = await self._soft_state_write(db, deleted=False)
        if moved:
            await post_save.send_after_commit(
                type(self), db=db, instance=self, created=False, using=db
            )
        return moved


# ---------------------------------------------------------------------------
# OwnershipMixin
# ---------------------------------------------------------------------------


class OwnershipMixin(Model):
    """Tracks who created and last modified a record.

    Fields:
        created_by: User ID set on first save
        updated_by: User ID set on every save

    Use save_as(user) to set ownership automatically.
    """

    class Meta:
        abstract = True

    # editable=False: ownership is set only by save_as()/privileged code (direct
    # assignment), never mass-assigned from a request body — otherwise a user
    # could POST {"created_by": <other_id>} to forge ownership and defeat the
    # owner-based ObjectPermission checks.
    created_by: int | None = Field(default=None, editable=False)
    updated_by: int | None = Field(default=None, editable=False)

    async def save_as(self, user, db=None):
        """Save with ownership tracking.

        Args:
            user: User instance (must have .id or .pk) or user ID (int).
        """
        user_id = (
            user
            if isinstance(user, int)
            # dynamic-attr: ``user`` is an arbitrary caller-supplied object; duck-typed probe for a ``pk`` then ``id`` attribute
            else getattr(user, "pk", getattr(user, "id", None))
        )

        store = owned_store(type(self))
        if self.created_by is None:
            store(self, "created_by", user_id)
        store(self, "updated_by", user_id)

        return await self.save(db=db)


# ---------------------------------------------------------------------------
# VersionedMixin (QuerySet defined first to avoid forward reference)
# ---------------------------------------------------------------------------


#: The columns VersionedMixin keeps for itself; no caller sets them.
_VERSION_BOOKKEEPING: frozenset[str] = frozenset({"version", "is_current", "entity_id"})

#: The SET entry every versioned change carries.
_VERSION_BUMP: str = immortal(f"{qi('version')} = {qi('version')} + 1")


def superseding_statement(
    meta: TableMeta, update_sql: str, returning: list[str] | None
) -> str:
    """Wrap an UPDATE of current versions so it keeps what it replaces.

    ``update_sql`` is ``UPDATE <table> SET … WHERE …`` over current versions,
    its SET carrying the version bump, with no RETURNING. The result is one
    statement: the UPDATE returns each matched row's values from before it
    (PostgreSQL's ``RETURNING OLD``), under the row lock the UPDATE holds, and
    a second data-modifying clause inserts them as history rows — a key of
    their own from the column's default, ``is_current = FALSE``, every other
    column as it was. The final SELECT answers the number of versions written,
    or with ``returning`` the named columns of the new versions.

    The history row's key comes from the database, so a versioned model needs
    a single primary key the database generates (``auto`` or a ``db_default``);
    anything else is refused by name.
    """
    pk = meta.pk_field
    if meta.is_composite_pk or (
        meta.auto_field != pk and pk not in meta.db_default_columns
    ):
        raise TypeError(
            f"versioned table {meta.table!r} needs a single primary key the "
            f"database generates (Field(auto=True) or a db_default): a "
            f"superseded version is kept under a key of its own"
        )
    kept = [c for c in meta.column_names if c != pk and c != "is_current"]
    outputs = [f"hd_old.{qi(c)} AS {qi(f'o{i}')}" for i, c in enumerate(kept)]
    if returning is not None:
        outputs.extend(
            f"hd_new.{qi(c)} AS {qi(f'n{j}')}" for j, c in enumerate(returning)
        )
        answer = ", ".join(f"{qi(f'n{j}')} AS {qi(c)}" for j, c in enumerate(returning))
    else:
        answer = "count(*) AS written"
    history_columns = ", ".join(qi(c) for c in (*kept, "is_current"))
    history_values = ", ".join(qi(f"o{i}") for i in range(len(kept)))
    return (
        f"WITH hd_superseded AS ({update_sql} "
        f"RETURNING WITH (OLD AS hd_old, NEW AS hd_new) {', '.join(outputs)}), "
        f"hd_history AS (INSERT INTO {qi(meta.table)} ({history_columns}) "
        f"SELECT {history_values}, FALSE FROM hd_superseded) "
        f"SELECT {answer} FROM hd_superseded"
    )


class VersionedQuerySet(QuerySet):
    """QuerySet that auto-filters to is_current=TRUE.

    Its hooks reach their MRO successor through a class attribute bound at
    class creation, for the reason :class:`SoftDeleteQuerySet` gives.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        bind_mro_successors(cls, VersionedQuerySet, QUERYSET_MIXIN_HOOKS)
        compile_hooks_per_class(cls)

    def __init__(self, *args, include_versions=False, **kwargs):
        type(self)._VersionedQuerySet_next_init(self, *args, **kwargs)
        self._include_versions = include_versions

    def _clone(self, **kwargs):
        qs = type(self)._VersionedQuerySet_next_clone(self, **kwargs)
        qs._include_versions = self._include_versions
        return qs

    def with_versions(self):
        """Include all versions (not just current)."""
        qs = self._clone()
        qs._include_versions = True
        return qs

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        """Add is_current=TRUE filter as a WhereNode child."""
        root = type(self)._VersionedQuerySet_next_build_where_tree(
            self, table_alias, join_aliases
        )
        if not self._include_versions:
            template = (
                f"{qi(table_alias)}.{_CURRENT_VERSION_CLAUSE}"
                if table_alias
                else _CURRENT_VERSION_CLAUSE
            )
            root.children.append(WhereNode(template=template))
        return root

    def _mixin_cache_key(self):
        successor = type(self)._VersionedQuerySet_next_mixin_cache_key
        return ("ver", self._include_versions) + successor(self)

    # No _collect_mixin_params override — is_current=TRUE has no bind params

    async def update(self, returning: list[str] | None = None, **values):
        """Change every matching current version, keeping the ones replaced.

        The versioned form of ``QuerySet.update``: one statement that raises
        each matched row's ``version`` by one as it sets ``values`` and, from
        the same row lock, inserts the version it replaced as a history row
        (:func:`superseding_statement`). The current row keeps its primary key,
        so everything that refers to the entity keeps referring to it. The
        WHERE is this queryset's — its filters, the current-version clause and
        any other mixin's (a soft-deleted row is not matched unless the
        queryset was widened with ``with_deleted()``).

        Refused: a queryset widened with ``with_versions()`` (history rows are
        never rewritten), and a SET of the mixin's own bookkeeping (``version``,
        ``is_current``, ``entity_id``) or of the primary key.

        Returns the number of versions written, or with ``returning`` the new
        versions' requested columns as ``list[dict]``.
        """
        sql, params, _ = self._update_statement(values, returning)
        db = self._get_db(for_write=True)
        if returning is not None:
            rows = await db.query(sql, *params)
            await invalidate_or_defer(get_query_cache(), self._model._meta.table, db=db)
            return rows
        written = await db.query_val(sql, *params)
        await invalidate_or_defer(get_query_cache(), self._model._meta.table, db=db)
        return written

    def _update_statement(
        self,
        values: dict[str, BindValue | Expression],
        returning: list[str] | None,
    ) -> tuple[str, list[BindValue], tuple[str, ...]]:
        """The superseding statement ``update()`` sends, unsent.

        Shared by ``update()`` and ``to_sql(kind="update")``, so the preview
        of a versioned update is the statement that keeps the replaced
        version, refused where the write is refused. Writes no file columns
        of its own: the third element is always empty.
        """
        model = self._model
        meta = model._meta
        owned = sorted(
            _VERSION_BOOKKEEPING.union((meta.pk_field,)).intersection(values)
        )
        if owned:
            raise ValueError(
                f"{model.__name__}.objects.update() cannot set {owned}: a "
                f"versioned row's key and version bookkeeping are the mixin's; "
                f"update() raises the version itself"
            )
        if self._include_versions:
            raise ValueError(
                f"{model.__name__}.objects.with_versions().update() refused: a "
                f"superseded version is history and is never rewritten; update "
                f"the current versions (drop with_versions())"
            )
        if returning is not None:
            if not returning:
                raise ValueError("returning must be a non-empty list of column names")
            unknown = sorted(set(returning).difference(meta.column_names))
            if unknown:
                raise ValueError(
                    f"update: returning columns {unknown} are not columns of "
                    f"{model.__name__}"
                )
        values = self._checked_update_values(values)
        values["version"] = F("version") + 1
        update_sql, params = self._build_update(values)
        return superseding_statement(meta, update_sql, returning), params, ()

    async def bulk_update(self, instances: list[object], fields: list[str]):
        """Refused: a versioned row is changed by ``save()`` or ``update()``.

        ``bulk_update`` writes each instance's values over its row in place
        with a CASE per column, which on a versioned model would rewrite the
        current version without keeping the one it replaces, and could not
        refuse a stale copy.
        """
        raise ValueError(
            f"{self._model.__name__}.objects.bulk_update() refused: a versioned "
            f"row keeps every version it replaces, which bulk_update's in-place "
            f"write cannot. save() each instance (refused if stale), or change "
            f"a set of rows with update()"
        )

    async def bulk_create(
        self,
        instances,
        *,
        batch_size: int | None = None,
        ignore_conflicts: bool = False,
        update_conflicts: bool = False,
        update_fields: list[str] | None = None,
        unique_fields: list[str] | None = None,
    ):
        """Create first versions in one INSERT; each becomes its own entity.

        A bulk-created row is version 1 of a new entity: ``entity_id`` is set to
        the row's key in the same transaction, as ``save()`` does for a first
        version. An instance that names an ``entity_id``, a version other than
        1 or a non-current flag would be a second version of some entity
        minted without superseding the first, and is refused before anything
        is written.

        The conflict options are refused: an upsert would rewrite a current
        version in place without keeping the one it replaces, and a skipped
        row would leave its instance without the entity the rest were given.
        ``batch_size`` is honoured.
        """
        model = self._model
        if ignore_conflicts or update_conflicts or update_fields or unique_fields:
            raise ValueError(
                f"{model.__name__}.objects.bulk_create() on a versioned model "
                f"takes no conflict options: a version is changed by save() or "
                f"update(), which keep the version they replace"
            )
        meta = model._meta
        for inst in instances:
            if (
                inst.entity_id is not None
                or inst.version != 1
                or inst.is_current is not True
            ):
                raise ValueError(
                    f"{model.__name__}.objects.bulk_create() creates first "
                    f"versions only (no entity_id, version 1, current); a later "
                    f"version comes from save() or update() of the current one"
                )
        if not instances:
            return []
        db = self._get_db(for_write=True)
        tx = contextlib.nullcontext() if db.in_transaction() else db.transaction()
        async with tx:
            # QuerySet's own bulk_create by name: this override exists to wrap
            # it, and no other mixin queryset overrides it.
            created = await QuerySet.bulk_create(self, instances, batch_size=batch_size)
            keys = [inst.pk for inst in created]
            await db.execute(
                f"UPDATE {qi(meta.table)} SET {qi('entity_id')} = {qi(meta.pk_field)} "
                f"WHERE {qi(meta.pk_field)} = ANY($1) AND {qi('entity_id')} IS NULL",
                keys,
            )
        store = owned_store(model)
        for inst, key in zip(created, keys):
            store(inst, "entity_id", key)
        return created


bind_mro_successors(VersionedQuerySet, VersionedQuerySet, QUERYSET_MIXIN_HOOKS)

# Compiled per composed class, for the reason given at the soft-delete hooks.
register_per_class_hooks(
    PerClassHooks(
        owner=VersionedQuerySet,
        sources={
            "__init__": (
                "def __init__(self, *args, include_versions=False, **kwargs):\n"
                "    _next(self, *args, **kwargs)\n"
                "    self._include_versions = include_versions\n"
            ),
            "_clone": (
                "def _clone(self, **kwargs):\n"
                "    qs = _next(self, **kwargs)\n"
                "    qs._include_versions = self._include_versions\n"
                "    return qs\n"
            ),
            "_build_where_tree": (
                "def _build_where_tree(self, table_alias=None, join_aliases=None):\n"
                "    root = _next(self, table_alias, join_aliases)\n"
                "    if not self._include_versions:\n"
                "        template = (\n"
                "            f'{qi(table_alias)}.{_CURRENT_VERSION_CLAUSE}'\n"
                "            if table_alias\n"
                "            else _CURRENT_VERSION_CLAUSE\n"
                "        )\n"
                "        root.children.append(WhereNode(template=template))\n"
                "    return root\n"
            ),
            "_mixin_cache_key": (
                "def _mixin_cache_key(self):\n"
                "    return ('ver', self._include_versions) + _next(self)\n"
            ),
        },
        namespace={
            "qi": qi,
            "WhereNode": WhereNode,
            "_CURRENT_VERSION_CLAUSE": _CURRENT_VERSION_CLAUSE,
        },
        peers={},
    )
)


class VersionedMixin(Model):
    """Versioned rows: every change keeps the version it replaced.

    An entity is one current row — the row its first save inserted, whose key
    never changes, so every foreign key, URL and timeline event that names
    the entity keeps naming it — plus one history row per version it has
    left behind. A change of the entity, whichever writer makes it, is one
    statement (:func:`superseding_statement`): the current row takes the new
    values and ``version + 1`` and, from the same row lock, the values it
    held are inserted as a history row (``is_current = FALSE``, a key of its
    own, the same ``entity_id``). That holds for ``save()``, the set-based
    ``objects.filter(...).update()``, a soft delete or restore on a model
    that also soft-deletes; ``bulk_update`` is refused, ``bulk_create``
    writes first versions only, and ``loaddata`` refuses to rewrite a row of
    a versioned table in place.

    A partial unique index on ``entity_id WHERE is_current`` holds "one
    current version per entity" for every writer, raw SQL included, and a
    unique index on ``(entity_id, version)`` holds "version N of an entity is
    one row": two writers can never both leave a version N behind, and the
    history read (``entity_id = $1 ORDER BY version``) is that index's scan
    rather than a sequential one. A versioned table's own unique indexes must
    be partial on ``is_current = TRUE`` too, since a history row repeats its
    entity's values.

    Querying:
        # Get current versions only (default)
        items = await MyModel.objects.all()
        # Get all versions
        items = await MyModel.objects.with_versions().all()
        # Get history for a specific entity
        history = await item.get_history()
    """

    class Meta:
        abstract = True
        indexes = [
            Index(
                fields=("entity_id",),
                unique=True,
                where="is_current = TRUE",
            ),
            Index(fields=("entity_id", "version"), unique=True),
        ]

    _queryset_class = VersionedQuerySet

    # The mixin's own bookkeeping (editable=False: no form, serializer or
    # admin page assigns it — a posted entity_id would fork the entity).
    version: int = Field(default=1, editable=False)
    is_current: bool = Field(default=True, editable=False)
    entity_id: int | None = Field(default=None, editable=False)

    async def save(self, db=None, *, update_fields=None, _using=None):
        """Versioned save: creates new version row, marks old as non-current.

        ``_using`` mirrors the base ``Model.save`` signature so a QuerySet that
        constructs-then-saves (``create``/``get_or_create``/``update_or_create``
        forward ``_using=self._using``) keeps its bound connection; dropping it
        here made ``get_or_create`` raise on any versioned model. This save owns
        its INSERT chain (it never delegates to ``super().save``), so the binding
        is resolved to a ``Database`` here rather than forwarded.
        """
        if db is None:
            if _using is not None:
                db = get_connections()[_using] if isinstance(_using, str) else _using
            else:
                # No explicit binding: resolve the write connection via
                # Meta.database / the router, exactly as base Model.save does —
                # not the global default, or a routed model's version rows would
                # be written to the wrong database.
                db = _resolve_instance_db(type(self), for_write=True)

        meta = self._meta
        # The version number, the current-row flag, the entity id and the key
        # the database generates are all this mixin's own bookkeeping.
        store = owned_store(type(self))
        pk_value = self.pk
        entity_id = self.entity_id

        if update_fields is not None:
            raise ValueError(
                f"{type(self).__name__} is versioned: every save appends a whole "
                f"new version row, so update_fields has nothing to narrow"
            )
        table = qi(meta.table)

        if pk_value is not None and entity_id is not None:
            # Existing entity — a new version, made FROM the version this
            # instance holds. The statement matches only while that version is
            # still current, so a stale copy (another writer made a newer
            # version since this one was read) writes nothing and is refused,
            # instead of replacing the other writer's version with one built
            # from old values. Two concurrent saves of one version serialize
            # on the row lock; the second finds it no longer current. The new
            # values, the version bump and the history row are one statement.
            expected_version = self.version
            await pre_save.send(sender=type(self), instance=self, created=False)
            columns, values = self._prepare_insert_values(meta)
            scope = meta.row_scope_column
            sets: list[str] = []
            params: list[BindValue] = []
            written: dict[str, BindValue] = {}
            for col, value in zip(columns, values):
                if col in _VERSION_BOOKKEEPING or col == meta.pk_field or col == scope:
                    continue
                params.append(value)
                sets.append(f"{qi(col)} = ${len(params)}")
                written[col] = value
            sets.append(_VERSION_BUMP)
            params.extend((entity_id, expected_version))
            n = len(params)
            where = (
                f"WHERE {qi('entity_id')} = ${n - 1} "
                f"AND {qi('version')} = ${n} AND {_CURRENT_VERSION_CLAUSE}"
            )
            if scope is not None:
                # A new version of a scoped (tenant) entity is written only in
                # the scope the entity is in; the scope column is never SET.
                params.append(self._row_scope_value())
                where += f" AND {qi(scope)} = ${len(params)}"
            moved = await db.query_val(
                superseding_statement(
                    meta,
                    f"UPDATE {table} SET {', '.join(sets)} {where}",
                    None,
                ),
                *params,
            )
            if not moved:
                raise StaleObjectError(
                    f"{type(self).__name__} version {expected_version} is no "
                    f"longer the current version; re-read it and edit that"
                )
            store(self, "version", expected_version + 1)
            store(self, "is_current", True)
            loaded = self._hyper_loaded
            store(
                self,
                "_hyper_loaded",
                {**loaded, **written} if loaded is not None else written,
            )
            # Announced once the new version is visible (now, or at COMMIT).
            await post_save.send_after_commit(
                type(self), db=db, instance=self, created=False, using=db
            )
        else:
            # New entity — first version
            store(self, "version", 1)
            store(self, "is_current", True)
            # The first version's scope (tenant) is stamped or refused as any
            # insert's is (see Model.save).
            self._scope_insert(self._scope_operator)

            await pre_save.send(sender=type(self), instance=self, created=True)
            # The INSERT and the entity_id back-fill are one unit: a first
            # version committed without its entity_id is a row no later save
            # or history read can find.
            tx = contextlib.nullcontext() if db.in_transaction() else db.transaction()
            async with tx:
                result = await self._insert(db, meta)
                if meta.auto_field and result is not None:
                    # dynamic-attr: assigning the DB-generated value onto this user model instance's auto column, whose name (meta.auto_field) is only known at runtime
                    store(self, meta.auto_field, result)

                # Set entity_id = pk for tracking across versions
                eid = self.entity_id
                if eid is None:
                    store(self, "entity_id", self.pk)
                    await db.execute(
                        f"UPDATE {table} SET {qi('entity_id')} = $1 "
                        f"WHERE {qi(meta.pk_field)} = $1",
                        self.pk,
                    )

            # Announced once the first version is visible (now, or at COMMIT).
            await post_save.send_after_commit(
                type(self), db=db, instance=self, created=True, using=db
            )

        return self

    async def get_history(self, db=None):
        """Get all versions of this entity, ordered by version."""
        if db is None:
            # Route to the model's bound DB (Meta.database) / router — the same
            # connection base Model.save/_resolve_instance_db picks — never the
            # bare global default, which for a routed model would land the write
            # (or a read-your-writes lookup) on the wrong database.
            db = _resolve_instance_db(type(self), for_write=True)

        meta = self._meta
        entity_id = self.entity_id or self.pk
        cols = ", ".join(qi(c) for c in meta.column_names)
        where = f"{qi('entity_id')} = $1"
        params: list[BindValue] = [entity_id]
        scope = meta.row_scope_column
        if scope is not None:
            # Every version of an entity is in its tenant; the history is read
            # there, and refused from another tenant's context.
            where += f" AND {qi(scope)} = $2"
            params.append(self._row_scope_read_value())
        rows = await db.query(
            f"SELECT {cols} FROM {qi(meta.table)} "
            f"WHERE {where} ORDER BY {qi('version')} ASC",
            *params,
        )
        return [type(self).from_record(row) for row in rows]


# The shared query-cache version counters' table is part of every application's
# schema, so ``hyper setup`` creates it wherever models exist — every model
# carries TimestampMixin, so every application imports this module. Imported
# last: the module declares a TimestampMixin model, which needs this module
# complete, and importing it from ``hyperdjango.models`` instead would reach
# back into this module half-built when this module is imported first. A plain
# module import, so importing ``query_cache_versions`` FIRST also works: it
# finds this module complete and this line finds it already in progress.
import hyperdjango.query_cache_versions  # noqa: E402, F401  — registers the model
