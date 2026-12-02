"""
Tests for upstream sync features — pg.zig batch execute, COPY FROM/TO,
admin ARIA, router path traversal, QuerySet only/defer, MultipleChoiceField dedup.

Run: uv run hyper-test upstream_sync
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
import time

from _test_meta import make_model

from hyperdjango.expressions import Q as _Q
from hyperdjango.query import QuerySet as _QuerySet
from hyperdjango.query import clear_compiled_cache as _clear_compiled_cache
from hyperdjango.testkit import isolated_database_url

passed = 0
failed = 0
errors: list[str] = []


def check(name, condition, msg=""):
    global passed, failed
    if condition:
        passed += 1
    else:
        failed += 1
        err = f"FAIL: {name}"
        if msg:
            err += f" — {msg}"
        errors.append(err)
        print(f"  ✗ {name} {msg}")


# ─── Admin ARIA accessibility tests ──────────────────────────────────────────


def test_admin_aria_nav():
    from hyperdjango.admin.templates import _TEMPLATE_HEADER

    check("Header uses sidebar layout", '<aside class="sidebar"' in _TEMPLATE_HEADER)
    check("Sidebar has aria-label", 'aria-label="Admin navigation"' in _TEMPLATE_HEADER)


def test_admin_aria_theme_toggle():
    from hyperdjango.admin.templates import _TEMPLATE_HEADER

    check(
        "Theme toggle has aria-label",
        'aria-label="Toggle dark/light mode"' in _TEMPLATE_HEADER,
    )


def test_admin_aria_result_count():
    from hyperdjango.admin.templates import TEMPLATE_LIST_PARTIAL

    check("Result count is live region", 'aria-live="polite"' in TEMPLATE_LIST_PARTIAL)
    check("Result count is atomic", 'aria-atomic="true"' in TEMPLATE_LIST_PARTIAL)


def test_admin_aria_alerts():
    from hyperdjango.admin.templates import TEMPLATE_FORM

    check("Error alerts have role=alert", 'role="alert"' in TEMPLATE_FORM)


def test_admin_aria_toast():
    from hyperdjango.admin.templates import TEMPLATE_LIST

    check("Toast has role=status", 'role="status"' in TEMPLATE_LIST)
    check("Toast has aria-live", 'aria-live="polite"' in TEMPLATE_LIST)


def test_admin_aria_field_error():
    from hyperdjango.admin.templates import (
        TEMPLATE_FIELD_ERROR,
        TEMPLATE_FIELD_VALID,
    )

    check("Field error has role=alert", 'role="alert"' in TEMPLATE_FIELD_ERROR)
    check("Field valid has role=status", 'role="status"' in TEMPLATE_FIELD_VALID)


def test_admin_aria_pagination():
    from hyperdjango.admin.templates import TEMPLATE_LIST_PARTIAL

    check("Pagination uses <nav>", '<nav class="pagination"' in TEMPLATE_LIST_PARTIAL)
    check(
        "Pagination has aria-label", 'aria-label="Pagination"' in TEMPLATE_LIST_PARTIAL
    )
    check(
        "Current page has aria-current", 'aria-current="page"' in TEMPLATE_LIST_PARTIAL
    )


def test_admin_aria_select_all():
    from hyperdjango.admin.templates import TEMPLATE_LIST_PARTIAL

    check(
        "Select-all has aria-label",
        'aria-label="Select all rows"' in TEMPLATE_LIST_PARTIAL,
    )


def test_admin_aria_action_select():
    from hyperdjango.admin.templates import TEMPLATE_LIST_PARTIAL

    check(
        "Action select has aria-label",
        'aria-label="Bulk action"' in TEMPLATE_LIST_PARTIAL,
    )


def test_admin_aria_delete_dialog():
    from hyperdjango.admin.templates import TEMPLATE_LIST

    check("Delete dialog has role=alertdialog", 'role="alertdialog"' in TEMPLATE_LIST)
    check(
        "Delete dialog has aria-label", 'aria-label="Confirm deletion"' in TEMPLATE_LIST
    )


def test_admin_aria_login():
    from hyperdjango.admin.templates import TEMPLATE_LOGIN

    check("Login username has id", 'id="id_username"' in TEMPLATE_LOGIN)
    check("Login password has id", 'id="id_password"' in TEMPLATE_LOGIN)
    check("Login fields have aria-required", 'aria-required="true"' in TEMPLATE_LOGIN)
    check("Login labels have for=", 'for="id_username"' in TEMPLATE_LOGIN)


# ─── MultipleChoiceField dedup tests ─────────────────────────────────────────


def test_multiple_choice_dedup_valid():
    from hyperdjango.rest import MultipleChoiceField

    field = MultipleChoiceField(choices=["a", "b", "c"])
    # Duplicated valid values should pass
    result = field.to_internal_value(["a", "a", "b", "b"])
    check("Dedup accepts duplicated valid values", result == ["a", "a", "b", "b"])


def test_multiple_choice_dedup_invalid():
    from hyperdjango.rest import MultipleChoiceField

    field = MultipleChoiceField(choices=["a", "b", "c"])
    # Duplicated invalid values should report each unique invalid value only once
    try:
        field.to_internal_value(["a", "x", "x", "y", "y"])
        check("Dedup rejects invalid values", False)
    except ValueError as e:
        msg = str(e)
        # Should list 'x' and 'y' only once each (not duplicated)
        check("Dedup error mentions x once", msg.count("'x'") == 1)
        check("Dedup error mentions y once", msg.count("'y'") == 1)


def test_multiple_choice_preserves_order():
    from hyperdjango.rest import MultipleChoiceField

    field = MultipleChoiceField(choices=["a", "b", "c"])
    result = field.to_internal_value(["c", "a", "b"])
    check("Order preserved in output", result == ["c", "a", "b"])


# ─── QuerySet .only() / .defer() tests ──────────────────────────────────────


def test_queryset_only():
    """Test that .only() restricts SELECT columns."""
    from hyperdjango.query import QuerySet

    # Real _meta via shared builder (scripts/_test_meta.py)
    FakeModel = make_model("users", ["id", "name", "email", "bio", "avatar"])

    qs = QuerySet(FakeModel).only("id", "name")
    sql, params = qs._build_select()
    check("Only generates targeted SELECT", '"id", "name"' in sql)
    check("Only excludes other columns", "email" not in sql)
    check("Only excludes bio", "bio" not in sql)


def test_queryset_defer():
    """Test that .defer() excludes specific columns."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name", "email", "bio", "avatar"])

    qs = QuerySet(FakeModel).defer("bio", "avatar")
    sql, params = qs._build_select()
    check("Defer includes id", "id" in sql)
    check("Defer includes name", "name" in sql)
    check("Defer includes email", "email" in sql)
    check("Defer excludes bio", "bio" not in sql)
    check("Defer excludes avatar", "avatar" not in sql)


def test_queryset_only_clone():
    """Test that .only() survives _clone()."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name", "email"])

    qs = QuerySet(FakeModel).only("id", "name").filter(id=1)
    check("Only survives clone", qs._only == ["id", "name"])
    check("Defer is None after only", qs._defer is None)


def test_queryset_defer_clone():
    """Test that .defer() survives _clone()."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name", "email"])

    qs = QuerySet(FakeModel).defer("email").filter(id=1)
    check("Defer survives clone", qs._defer == ["email"])
    check("Only is None after defer", qs._only is None)


def test_queryset_only_overrides_defer():
    """Test that .only() clears any previous .defer()."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name", "email"])

    qs = QuerySet(FakeModel).defer("email").only("id")
    check("Only overrides defer", qs._only == ["id"])
    check("Defer cleared by only", qs._defer is None)


# ─── pk alias translation ────────────────────────────────────────────────────


def _where_of(qs) -> str:
    compiled = qs.to_sql()
    return compiled.sql.split("WHERE", 1)[-1].strip()


def test_pk_alias_filter():
    """filter(pk=...) addresses the real PK column, not a column named 'pk'."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name", "email"])

    compiled = QuerySet(FakeModel).filter(pk=1).to_sql()
    check("filter(pk=) uses the PK column", '"id" = $1' in compiled.sql, compiled.sql)
    check("filter(pk=) emits no bare pk", '"pk"' not in compiled.sql, compiled.sql)
    check("filter(pk=) binds the value", compiled.params == [1], compiled.params)


def test_pk_alias_non_id_pk():
    """The alias resolves to whatever the model's PK column is called."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("docs", ["uid", "title"], pk="uid", auto_pk=False)

    compiled = QuerySet(FakeModel).filter(pk="x").to_sql()
    check("filter(pk=) resolves to uid", '"uid" = $1' in compiled.sql, compiled.sql)
    check("filter(pk=) is not literal pk", '"pk"' not in compiled.sql, compiled.sql)


def test_pk_alias_matches_explicit_column():
    """filter(pk=v) and filter(<pkcol>=v) compile identically."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name"])

    alias = QuerySet(FakeModel).filter(pk=7).to_sql()
    explicit = QuerySet(FakeModel).filter(id=7).to_sql()
    check(
        "pk= equals id=", (alias.sql, alias.params) == (explicit.sql, explicit.params)
    )


def test_pk_alias_lookups():
    """Every lookup suffix works through the alias."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name"])

    gt = _where_of(QuerySet(FakeModel).filter(pk__gt=3))
    check("pk__gt", gt == '"id" > $1', gt)

    in_ = QuerySet(FakeModel).filter(pk__in=[1, 2]).to_sql()
    check("pk__in column", '"id" = ANY($1)' in in_.sql, in_.sql)
    check("pk__in params", in_.params == [[1, 2]], in_.params)

    isnull = _where_of(QuerySet(FakeModel).filter(pk__isnull=False))
    check("pk__isnull", isnull == '"id" IS NOT NULL', isnull)


def test_pk_alias_exclude():
    """exclude(pk__in=...) negates against the real column."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name"])

    compiled = QuerySet(FakeModel).exclude(pk__in=[1, 2]).to_sql()
    check("exclude(pk__in) uses id", '"id" = ANY($1)' in compiled.sql, compiled.sql)
    check("exclude(pk__in) negates", "NOT (" in compiled.sql, compiled.sql)
    check("exclude(pk__in) params", compiled.params == [[1, 2]], compiled.params)


def test_pk_alias_in_q():
    """A Q() leaf carrying the alias is translated too."""
    from hyperdjango.expressions import Q
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name"])

    where = _where_of(QuerySet(FakeModel).filter(Q(pk=1) | Q(pk=2)))
    check("Q(pk=) translated", where == '("id" = $1 OR "id" = $2)', where)

    nested = _where_of(QuerySet(FakeModel).filter(~Q(pk=5)))
    check("~Q(pk=) translated", '"id" = $1' in nested, nested)
    check("~Q(pk=) has no bare pk", '"pk"' not in nested, nested)


def test_pk_alias_delete_and_update_sql():
    """The alias reaches the DELETE/UPDATE builders already translated."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("users", ["id", "name"])

    deleted = QuerySet(FakeModel).filter(pk=3).to_sql(kind="delete")
    check("DELETE uses id", 'WHERE "id" = $1' in deleted.sql, deleted.sql)


def test_pk_alias_does_not_shadow_a_real_column():
    """A model that declares a column named 'pk' keeps it."""
    from hyperdjango.query import QuerySet

    FakeModel = make_model("legacy", ["id", "pk", "name"])

    where = _where_of(QuerySet(FakeModel).filter(pk="raw"))
    check("real pk column wins", where == '"pk" = $1', where)


def test_pk_alias_cache_key_shared():
    """pk= and id= share a compiled-cache entry rather than colliding wrongly."""
    from hyperdjango.query import QuerySet, clear_compiled_cache

    FakeModel = make_model("users", ["id", "name"])

    clear_compiled_cache()
    first = QuerySet(FakeModel).filter(pk=1).to_sql()
    second = QuerySet(FakeModel).filter(id=2).to_sql()
    check("cache-shared sql", first.sql == second.sql, f"{first.sql} / {second.sql}")
    check("cache-shared params", second.params == [2], second.params)


# ─── pk alias across a relation span ─────────────────────────────────────────
#
# `author__pk` addresses the PRIMARY KEY OF THE RELATED MODEL, so the column it
# stands for can only come from that model's meta. These models are registered
# under table names no other test claims, because the FK resolver reads the
# process-wide table registry.

_SpanPublisher = make_model(
    "span_publishers",
    ["id", "name"],
    class_name="SpanPublisher",
    register=True,
)
_SpanAuthor = make_model(
    "span_authors",
    ["id", "name", "publisher_id"],
    class_name="SpanAuthor",
    fks={"publisher_id": "span_publishers"},
    register=True,
)
_SpanBook = make_model(
    "span_books",
    ["id", "title", "author_id"],
    class_name="SpanBook",
    fks={"author_id": "span_authors"},
    register=True,
)
_SpanUidAuthor = make_model(
    "span_uid_authors",
    ["uid", "name"],
    pk="uid",
    auto_pk=False,
    class_name="SpanUidAuthor",
    register=True,
)
_SpanUidBook = make_model(
    "span_uid_books",
    ["id", "title", "author_id"],
    class_name="SpanUidBook",
    fks={"author_id": "span_uid_authors"},
    register=True,
)
_SpanRealPkAuthor = make_model(
    "span_realpk_authors",
    ["id", "pk", "name"],
    class_name="SpanRealPkAuthor",
    register=True,
)
_SpanRealPkBook = make_model(
    "span_realpk_books",
    ["id", "title", "author_id"],
    class_name="SpanRealPkBook",
    fks={"author_id": "span_realpk_authors"},
    register=True,
)


def test_spanning_pk_filter():
    """filter(author_id__pk=1) resolves against the RELATED model's PK column."""
    compiled = _QuerySet(_SpanBook).filter(author_id__pk=1).to_sql()
    check("span pk joins the related table", 'LEFT JOIN "span_authors"' in compiled.sql)
    check("span pk emits no bare pk", '"."pk"' not in compiled.sql, compiled.sql)
    check("span pk binds the value", compiled.params == [1], compiled.params)
    explicit = _QuerySet(_SpanBook).filter(author_id__id=1).to_sql()
    check(
        "span pk equals the explicit related column",
        (compiled.sql, compiled.params) == (explicit.sql, explicit.params),
        f"{compiled.sql} / {explicit.sql}",
    )


def test_spanning_pk_shorthand_spelling():
    """The `author` shorthand for the `author_id` FK column spans too."""
    compiled = _QuerySet(_SpanBook).filter(author__pk=1).to_sql()
    explicit = _QuerySet(_SpanBook).filter(author__id=1).to_sql()
    check(
        "shorthand span pk equals the explicit column",
        (compiled.sql, compiled.params) == (explicit.sql, explicit.params),
        f"{compiled.sql} / {explicit.sql}",
    )


def test_spanning_pk_non_id_related_pk():
    """The alias resolves to whatever the RELATED model's PK column is called."""
    compiled = _QuerySet(_SpanUidBook).filter(author_id__pk="x").to_sql()
    check("span pk resolves to uid", '"."uid" = $1' in compiled.sql, compiled.sql)
    check("span pk is not literal pk", '"."pk"' not in compiled.sql, compiled.sql)


def test_spanning_pk_exclude_in():
    """exclude(author_id__pk__in=[...]) negates against the related PK column."""
    compiled = _QuerySet(_SpanBook).exclude(author_id__pk__in=[1, 2]).to_sql()
    check(
        "span exclude uses the related id",
        '"."id" = ANY($1)' in compiled.sql,
        compiled.sql,
    )
    check("span exclude negates", "NOT (" in compiled.sql, compiled.sql)
    check("span exclude params", compiled.params == [[1, 2]], compiled.params)
    check("span exclude emits no bare pk", '"."pk"' not in compiled.sql, compiled.sql)


def test_spanning_pk_lookup_suffixes():
    """A lookup suffix rides along after the alias is resolved."""
    gt = _QuerySet(_SpanBook).filter(author_id__pk__gt=3).to_sql()
    check("span pk__gt", '"."id" > $1' in gt.sql, gt.sql)
    isnull = _QuerySet(_SpanBook).filter(author_id__pk__isnull=True).to_sql()
    check("span pk__isnull", '"."id" IS NULL' in isnull.sql, isnull.sql)


def test_pk_suffix_must_be_a_lookup_or_transform():
    """`pk` resolves to a COLUMN, so nothing can be traversed past it.

    `author__pk__name` used to be rewritten to `author__id__name` and forwarded
    verbatim, where the lookup resolver read `name` as a further column under
    the primary key and failed obscurely, far from the filter that wrote it.
    """
    model = make_model("pk_suffix_users", ["id", "name"])
    for key in ("pk__name", "pk__author", "pk__gt__name"):
        try:
            _QuerySet(model).filter(**{key: 1})
        except ValueError as exc:
            check(
                f"{key} is rejected",
                "nor a lookup or transform" in str(exc),
                str(exc),
            )
            check(f"{key} error names the key", key in str(exc), str(exc))
        else:
            check(f"{key} is rejected", False, "no error raised")

    # The same rule across a relation span, and on exclude() too.
    try:
        _QuerySet(_SpanBook).filter(author__pk__name=1)
    except ValueError as exc:
        check("spanned pk suffix rejected", "author__pk__name" in str(exc), str(exc))
        check("error names the real column", "'id'" in str(exc), str(exc))
    else:
        check("spanned pk suffix rejected", False, "no error raised")

    try:
        _QuerySet(_SpanBook).exclude(author_id__pk__name=1)
    except ValueError as exc:
        check("exclude rejects it too", "author_id__pk__name" in str(exc), str(exc))
    else:
        check("exclude rejects it too", False, "no error raised")


def test_pk_suffix_accepts_transform_chains():
    """A transform, alone or followed by a lookup, is a legitimate suffix."""
    lower = _QuerySet(_SpanUidBook).filter(author_id__pk__lower="x").to_sql()
    check("transform applies to the resolved column", "LOWER(" in lower.sql, lower.sql)
    check("transform names no bare pk", '"."pk"' not in lower.sql, lower.sql)

    chained = (
        _QuerySet(_SpanUidBook).filter(author_id__pk__lower__contains="x").to_sql()
    )
    check("transform + lookup", "LOWER(" in chained.sql, chained.sql)
    check("transform + lookup uses LIKE", "LIKE" in chained.sql, chained.sql)


def test_spanning_pk_two_hops():
    """A two-hop span resolves against the model at the far end."""
    compiled = _QuerySet(_SpanBook).filter(author_id__publisher_id__pk=9).to_sql()
    explicit = _QuerySet(_SpanBook).filter(author_id__publisher_id__id=9).to_sql()
    check(
        "two-hop span pk equals the explicit column",
        (compiled.sql, compiled.params) == (explicit.sql, explicit.params),
        f"{compiled.sql} / {explicit.sql}",
    )
    check(
        "two-hop span joins both tables",
        "span_authors" in compiled.sql and "span_publishers" in compiled.sql,
        compiled.sql,
    )


def test_spanning_pk_in_q():
    """A Q leaf at any depth gets the same translation."""
    where = _where_of(
        _QuerySet(_SpanBook).filter(_Q(author_id__pk=1) | _Q(author_id__pk=2))
    )
    check("Q span pk translated", '"."pk"' not in where, where)
    check("Q span pk uses id", where.count('"."id" = $') == 2, where)


def test_spanning_pk_does_not_shadow_a_real_related_column():
    """A RELATED model that declares a column named 'pk' keeps it."""
    compiled = _QuerySet(_SpanRealPkBook).filter(author_id__pk="raw").to_sql()
    check("real related pk column wins", '"."pk" = $1' in compiled.sql, compiled.sql)


def test_spanning_pk_cache_key_shared():
    """author__pk= and author__id= share one compiled-cache entry."""
    _clear_compiled_cache()
    first = _QuerySet(_SpanBook).filter(author_id__pk=1).to_sql()
    second = _QuerySet(_SpanBook).filter(author_id__id=2).to_sql()
    check(
        "span cache-shared sql", first.sql == second.sql, f"{first.sql} / {second.sql}"
    )
    check("span cache-shared params", second.params == [2], second.params)


def test_spanning_pk_unresolvable_segment_is_refused():
    """A `__pk` that is not reached through FK hops is not a span.

    ``pk`` after a plain column is neither a field of a related model nor a
    lookup or transform, so ``filter()`` refuses the key by name when it is
    written. It used to compile as a column literally named ``name__pk``,
    which PostgreSQL then refused far from the filter that wrote it.
    """
    FakeModel = make_model("plain_rows", ["id", "name"])
    try:
        compiled = _QuerySet(FakeModel).filter(name__pk=1).to_sql()
    except ValueError as exc:
        check(
            "unresolvable span is refused, naming the key and the part",
            "'name__pk'" in str(exc) and "'pk'" in str(exc),
            str(exc),
        )
    else:
        check("unresolvable span is refused", False, f"compiled {compiled.sql}")


# ─── Database native fallback removal tests ──────────────────────────────────


def test_no_use_native_flag():
    """Verify _USE_NATIVE flag has been removed from database.py."""
    import hyperdjango.database as db_mod

    check("No _USE_NATIVE flag", not hasattr(db_mod, "_USE_NATIVE"))


def test_native_imports_direct():
    """Verify native functions are imported directly (no try/except)."""
    import inspect

    source = inspect.getsource(sys.modules["hyperdjango.database"])
    check("No try/except ImportError", "except ImportError" not in source)
    check("No _USE_NATIVE", "_USE_NATIVE" not in source)


def test_no_inline_asyncio_import():
    """Verify asyncio is imported at top level, not inline."""
    import inspect

    source = inspect.getsource(sys.modules["hyperdjango.database"])
    # Count 'import asyncio' — should appear exactly once (at top)
    count = source.count("import asyncio")
    check("asyncio imported once at top", count == 1)


def test_copy_methods_exist():
    """Verify copy_from and copy_to methods exist on Database."""
    from hyperdjango.database import Database

    check("Database has copy_from", hasattr(Database, "copy_from"))
    check("Database has copy_to", hasattr(Database, "copy_to"))


def test_execute_many_exists():
    """Verify execute_many method exists on Database."""
    from hyperdjango.database import Database

    check("Database has execute_many", hasattr(Database, "execute_many"))


# ─── Conf constants tests ────────────────────────────────────────────────────


def test_conf_thread_pool_constants():
    from hyperdjango.capacity import WORKER_HARD_MAX
    from hyperdjango.conf import DEFAULT_THREAD_POOL_SIZE, MAX_THREAD_POOL_SIZE

    check("DEFAULT_THREAD_POOL_SIZE is 24", DEFAULT_THREAD_POOL_SIZE == 24)
    check(
        "MAX_THREAD_POOL_SIZE matches the native hard ceiling",
        MAX_THREAD_POOL_SIZE == WORKER_HARD_MAX,
    )


# ─── Live database tests ─────────────────────────────────────────────────────


async def test_live_database():
    """Live database tests for COPY FROM/TO, batch execute, and server cursors."""
    from hyperdjango.database import Database, set_db

    DB_URL = isolated_database_url()
    db = Database(DB_URL, max_size=5)

    try:
        await db.connect()
    except Exception as e:
        print(f"  ⚠ Skipping live DB tests (cannot connect: {e})")
        return

    set_db(db)

    # Use PID-scoped table name to avoid conflicts when tests run in parallel
    tbl = f"test_upstream_sync_{os.getpid()}"

    try:
        # Setup test table
        await db.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")
        await db.execute(f"""
            CREATE TABLE {tbl} (
                id SERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                value INTEGER NOT NULL
            )
        """)

        # ── Test batch execute_many ──
        start = time.perf_counter()
        await db.execute_many(
            f"INSERT INTO {tbl} (name, value) VALUES ($1, $2)",
            [(f"batch_{i}", i * 10) for i in range(100)],
        )
        batch_elapsed = time.perf_counter() - start

        count = await db.query_val(f"SELECT COUNT(*) FROM {tbl}")
        check("Batch execute inserted 100 rows", count == 100)
        print(f"  ℹ Batch insert 100 rows: {batch_elapsed * 1000:.1f}ms")

        # ── Test COPY FROM ──
        await db.execute(f"DELETE FROM {tbl}")
        rows = [[f"copy_{i}", str(i * 5)] for i in range(200)]
        copied = await db.copy_from(tbl, ["name", "value"], rows)
        check("COPY FROM returns row count", copied == 200)

        count = await db.query_val(f"SELECT COUNT(*) FROM {tbl}")
        check("COPY FROM inserted 200 rows", count == 200)

        # Verify data integrity
        first = await db.query_one(
            f"SELECT name, value FROM {tbl} WHERE name = $1", "copy_0"
        )
        check(
            "COPY FROM data correct", first["name"] == "copy_0" and first["value"] == 0
        )

        last = await db.query_one(
            f"SELECT name, value FROM {tbl} WHERE name = $1", "copy_199"
        )
        check(
            "COPY FROM last row correct",
            last["name"] == "copy_199" and last["value"] == 995,
        )

        # ── Test COPY TO ──
        rows_out = await db.copy_to(f"COPY {tbl} (name, value) TO STDOUT")
        check("COPY TO returns rows", len(rows_out) == 200)
        check("COPY TO first row has tab separator", "\t" in rows_out[0])

        # ── Test .only() with real query ──
        # Add some rows with known data
        await db.execute(f"DELETE FROM {tbl}")
        await db.execute(
            f"INSERT INTO {tbl} (name, value) VALUES ($1, $2)",
            "alice",
            42,
        )

        # Query with only specific columns
        result = await db.query(f"SELECT name FROM {tbl} WHERE name = $1", "alice")
        check("Column-specific query works", len(result) == 1)
        check("Column-specific returns name", result[0]["name"] == "alice")

        # ── Test batch execute_many with empty list ──
        await db.execute_many(
            f"INSERT INTO {tbl} (name, value) VALUES ($1, $2)",
            [],  # empty
        )
        check("Empty execute_many is no-op", True)

        # ── Benchmark: native dicts vs tuple+Python dicts ──
        await db.execute(f"DELETE FROM {tbl}")
        await db.execute_many(
            f"INSERT INTO {tbl} (name, value) VALUES ($1, $2)",
            [(f"bench_{i}", i) for i in range(1000)],
        )

        import json as json_mod

        from hyperdjango._hyperdjango_native import _db_get_last_columns
        from hyperdjango._hyperdjango_native import _db_query as _native_query
        from hyperdjango._hyperdjango_native import (
            _db_query_dicts as _native_query_dicts,
        )
        from hyperdjango._hyperdjango_native import (
            _db_query_json as _native_query_json,
        )

        sql = f"SELECT id, name, value FROM {tbl} ORDER BY id"

        # The native dict path answers exactly what the tuple path assembled
        # in Python answers. How much faster it is is a benchmark's question
        # (scripts/bench_db_query_dicts.py), never a race inside the suite.
        native_rows = _native_query_dicts(db._pool_handle, sql, [])
        raw_rows = _native_query(db._pool_handle, sql, [])
        col_names = [col[0] for col in _db_get_last_columns()]
        assembled = [dict(zip(col_names, row, strict=True)) for row in raw_rows]
        check(
            "native dicts equal the tuple rows assembled into dicts",
            len(native_rows) == 1000 and native_rows == assembled,
        )

        # ── Test native JSON serialization ──
        json_bytes = _native_query_json(db._pool_handle, sql, [])
        check("query_json returns bytes", isinstance(json_bytes, bytes))
        parsed = json_mod.loads(json_bytes)
        check("JSON is valid array", isinstance(parsed, list))
        check("JSON has 1000 rows", len(parsed) == 1000)
        check("JSON id is int", isinstance(parsed[0]["id"], int))
        check("JSON name is string", isinstance(parsed[0]["name"], str))
        check("JSON value is int", isinstance(parsed[0]["value"], int))
        check(
            "native JSON is the same rows the dict path returns",
            parsed == native_rows,
        )

        # Cleanup
        await db.execute(f"DROP TABLE IF EXISTS {tbl} CASCADE")

    finally:
        await db.disconnect()


# ─── Main ────────────────────────────────────────────────────────────────────


def main():
    global passed, failed

    print("=" * 60)
    print("Upstream Sync Feature Tests")
    print("=" * 60)

    # Admin ARIA tests
    print("\n── Admin ARIA Accessibility ──")
    test_admin_aria_nav()
    test_admin_aria_theme_toggle()
    test_admin_aria_result_count()
    test_admin_aria_alerts()
    test_admin_aria_toast()
    test_admin_aria_field_error()
    test_admin_aria_pagination()
    test_admin_aria_select_all()
    test_admin_aria_action_select()
    test_admin_aria_delete_dialog()
    test_admin_aria_login()

    # MultipleChoiceField dedup
    print("\n── MultipleChoiceField Dedup ──")
    test_multiple_choice_dedup_valid()
    test_multiple_choice_dedup_invalid()
    test_multiple_choice_preserves_order()

    # QuerySet only/defer
    print("\n── QuerySet .only()/.defer() ──")
    test_queryset_only()
    test_queryset_defer()
    test_queryset_only_clone()
    test_queryset_defer_clone()
    test_queryset_only_overrides_defer()

    # pk alias translation
    print("\n── pk alias translation ──")
    test_pk_alias_filter()
    test_pk_alias_non_id_pk()
    test_pk_alias_matches_explicit_column()
    test_pk_alias_lookups()
    test_pk_alias_exclude()
    test_pk_alias_in_q()
    test_pk_alias_delete_and_update_sql()
    test_pk_alias_does_not_shadow_a_real_column()
    test_pk_alias_cache_key_shared()

    # pk alias across a relation span
    print("\n── pk alias across a relation span ──")
    test_spanning_pk_filter()
    test_spanning_pk_shorthand_spelling()
    test_spanning_pk_non_id_related_pk()
    test_spanning_pk_exclude_in()
    test_spanning_pk_lookup_suffixes()
    test_pk_suffix_must_be_a_lookup_or_transform()
    test_pk_suffix_accepts_transform_chains()
    test_spanning_pk_two_hops()
    test_spanning_pk_in_q()
    test_spanning_pk_does_not_shadow_a_real_related_column()
    test_spanning_pk_cache_key_shared()
    test_spanning_pk_unresolvable_segment_is_refused()

    # Database cleanup
    print("\n── Database Native Cleanup ──")
    test_no_use_native_flag()
    test_native_imports_direct()
    test_no_inline_asyncio_import()
    test_copy_methods_exist()
    test_execute_many_exists()

    # Conf constants
    print("\n── Configuration Constants ──")
    test_conf_thread_pool_constants()

    # Live database tests
    print("\n── Live Database Tests ──")
    asyncio.run(test_live_database())

    # Summary
    print("\n" + "=" * 60)
    total = passed + failed
    print(f"Results: {passed}/{total} passed, {failed} failed")
    if errors:
        print("\nFailures:")
        for e in errors:
            print(f"  {e}")
    print("=" * 60)

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
