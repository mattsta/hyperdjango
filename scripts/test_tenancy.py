"""Tests for multi-tenant / hierarchical ownership system.

Tests TenantRef, ContextVar lifecycle, TenantQuerySet auto-filtering,
TenantMixin, QuerySet composition with SoftDeleteMixin, TenantMiddleware
with all resolvers, admin injection, the ORM tenant stamp, and that
non-tenant models are completely unaffected.
"""

# hyper-test: db_isolated

import asyncio
import sys
import threading

from hyperdjango.auth.user import AnonymousUser, SessionUser
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.mixins import SoftDeleteMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.tenancy import (
    TenantKind,
    TenantMiddleware,
    TenantMixin,
    TenantRef,
    TenantResolutionError,
    TenantStatus,
    TenantVerifier,
    TenantWriteRefused,
    clear_tenant,
    get_tenant,
    get_tenant_hierarchy,
    inject_tenant_condition,
    make_header_resolver,
    make_subdomain_resolver,
    make_url_resolver,
    make_user_resolver,
    set_tenant,
    tenant_context,
)
from hyperdjango.testkit import isolated_database_url

DB_URL = isolated_database_url()


def run_async(coro):
    return asyncio.run(coro)


# ── Test models ───────────────────────────────────────────────────────────


class TenantPost(TenantMixin, Model):
    class Meta:
        table = "test_tenant_posts"

    id: int = Field(primary_key=True, auto=True)
    tenant_id: int = Field(index=True)
    title: str = Field(max_length=200)
    status: str = Field(max_length=20, default="draft")


class NonTenantPost(Model):
    class Meta:
        table = "test_nontenant_posts"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)


class TenantSoftPost(TenantMixin, SoftDeleteMixin, Model):
    class Meta:
        table = "test_tenant_soft_posts"

    id: int = Field(primary_key=True, auto=True)
    tenant_id: int = Field(index=True)
    title: str = Field(max_length=200)
    is_deleted: bool = Field(default=False)
    deleted_at: str | None = Field(default=None)


# ── TenantRef + Context tests ────────────────────────────────────────────


def test_tenant_ref_creation():
    """TenantRef stores tenant_id, hierarchy, and type."""
    ref = TenantRef(tenant_id=42)
    assert ref.tenant_id == 42
    assert ref.hierarchy == ()
    assert ref.kind is TenantKind.TENANT
    assert ref.slug == ""

    ref2 = TenantRef(tenant_id=1, hierarchy=(1, 2, 3), kind=TenantKind.ORGANIZATION)
    assert ref2.hierarchy == (1, 2, 3)
    assert ref2.kind is TenantKind.ORGANIZATION
    assert ref2.is_organization
    print("  PASS: TenantRef creation")


def test_context_set_get_clear():
    """set_tenant/get_tenant/clear_tenant lifecycle."""
    assert get_tenant() is None  # Initial state

    set_tenant(42)
    t = get_tenant()
    assert t is not None
    assert t.tenant_id == 42

    clear_tenant()
    assert get_tenant() is None
    print("  PASS: Context set/get/clear lifecycle")


def test_tenant_context_manager():
    """tenant_context() context manager scopes and restores."""
    assert get_tenant() is None

    with tenant_context(tenant_id=10, hierarchy=[10, 1]):
        t = get_tenant()
        assert t.tenant_id == 10
        assert t.hierarchy == (10, 1)

    assert get_tenant() is None  # Restored after exit
    print("  PASS: tenant_context manager")


def test_tenant_context_nesting():
    """Nested tenant contexts restore correctly."""
    with tenant_context(tenant_id=1):
        assert get_tenant().tenant_id == 1
        with tenant_context(tenant_id=2):
            assert get_tenant().tenant_id == 2
        assert get_tenant().tenant_id == 1

    assert get_tenant() is None
    print("  PASS: Nested tenant contexts")


def test_tenant_context_thread_isolation():
    """Each thread has its own tenant context."""
    results = {}

    def worker(name, tid):
        with tenant_context(tenant_id=tid):
            results[name] = get_tenant().tenant_id

    t1 = threading.Thread(target=worker, args=("t1", 100))
    t2 = threading.Thread(target=worker, args=("t2", 200))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert results["t1"] == 100
    assert results["t2"] == 200
    assert get_tenant() is None  # Main thread unaffected
    print("  PASS: Thread isolation")


# ── TenantQuerySet tests ─────────────────────────────────────────────────


def _where_clause(sql: str) -> str:
    """Extract the WHERE clause from SQL for assertion checks."""
    idx = sql.find("WHERE")
    return sql[idx:] if idx >= 0 else ""


def test_queryset_no_context_fails_closed():
    """TENANT_STRICT (default): no tenant context → never-match, ZERO rows.

    SECURITY: this is the guarantee that an anonymous / no-tenant request can't
    read every tenant's data. The query must not run globally.
    """
    clear_tenant()
    qs = TenantPost.objects.filter(status="draft")
    sql, params = qs._build_select()
    where = _where_clause(sql)
    assert '"tenant_id" = ' not in where  # not scoped to a real tenant
    assert "1 = 0" in where  # fail-closed never-match injected
    print("  PASS: QuerySet without context — fails closed (0 rows)")


def test_queryset_no_context_nonstrict_opt_out():
    """TENANT_STRICT=False restores the legacy 'no context → global' behaviour."""
    from unittest.mock import patch

    clear_tenant()
    with patch("hyperdjango.tenancy.get_setting", return_value=False):
        qs = TenantPost.objects.filter(status="draft")
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert '"tenant_id" = ' not in where
        assert "1 = 0" not in where  # no fail-closed filter when opted out
    print("  PASS: TENANT_STRICT=False — legacy global behaviour")


def test_create_refuses_forged_tenant_in_context():
    """SECURITY: a create inside tenant 42's context that names tenant 999
    (e.g. mass-assigned from a request body) is refused by name — never
    written into 999, never silently rewritten. A create naming no tenant is
    stamped with the context's."""
    with tenant_context(tenant_id=42):
        forged = TenantPost(title="x", tenant_id=999)  # attacker-supplied 999
        refused = False
        try:
            forged._scope_insert(False)
        except TenantWriteRefused:
            refused = True
        assert refused, "a forged tenant_id inside a context must be refused"
        post = TenantPost(title="x")
        post._scope_insert(False)
        assert post.tenant_id == 42, f"not stamped: {post.tenant_id}"
    print("  PASS: forged tenant_id refused; unnamed tenant stamped from context")


def test_update_refuses_other_tenant():
    """SECURITY: an instance write inside tenant 42's context of a row that
    names tenant 999 is refused — the WHERE never matches another tenant's
    row and tenant_id is never SET."""
    with tenant_context(tenant_id=42):
        post = TenantPost(title="x", tenant_id=999)
        refused = False
        try:
            post._row_scope_value()
        except TenantWriteRefused:
            refused = True
        assert refused
        own = TenantPost(title="x", tenant_id=42)
        assert own._row_scope_value() == 42
    print("  PASS: write of another tenant's row refused inside a context")


def test_create_no_context_strict_raises():
    """SECURITY: creating a tenant row with no context is refused (strict),
    with or without a tenant_id — no unowned rows, no self-chosen owners."""
    clear_tenant()
    for post in (TenantPost(title="x"), TenantPost(title="x", tenant_id=7)):
        raised = False
        try:
            post._scope_insert(False)
        except TenantWriteRefused:
            raised = True
        assert raised, "strict mode must refuse a no-context create"
    print("  PASS: no-context create refused (strict)")


def test_create_no_context_explicit_id_through_unscoped():
    """CLI/admin: with no context, a create names its tenant only through the
    explicit cross-tenant verb (``unscoped()``), which passes operator=True —
    and must name one."""
    clear_tenant()
    post = TenantPost(title="x", tenant_id=7)
    post._scope_insert(True)
    assert post.tenant_id == 7
    unnamed = TenantPost(title="x")
    raised = False
    try:
        unnamed._scope_insert(True)
    except TenantWriteRefused:
        raised = True
    assert raised, "an unscoped create must name its tenant"
    print("  PASS: no-context create through unscoped() names its tenant")


def test_cache_key_one_template_per_scope_mode():
    """SECURITY + cache: scoped, unscoped and fail-closed queries compile
    different WHEREs, so their compiled-SQL keys differ and an unscoped
    template is never reused for a scoped query. Two tenants share one
    template: the tenant id is a BOUND value, carried in the parameters."""
    with tenant_context(tenant_id=1):
        qs1 = TenantPost.objects.filter(status="x")
        k1 = qs1._fast_where_key()
        p1 = qs1._collect_where_params()
    with tenant_context(tenant_id=2):
        qs2 = TenantPost.objects.filter(status="x")
        k2 = qs2._fast_where_key()
        p2 = qs2._collect_where_params()
    k_unscoped = TenantPost.objects.unscoped().filter(status="x")._fast_where_key()
    clear_tenant()
    k_empty = TenantPost.objects.filter(status="x")._fast_where_key()
    assert k1 == k2, f"tenants must share one compiled template: {k1} {k2}"
    assert p1 == ["x", 1] and p2 == ["x", 2], (p1, p2)
    keys = {k1, k_unscoped, k_empty}
    assert len(keys) == 3, f"scope modes must differ, got {keys}"
    print("  PASS: one template per scope mode, tenant id bound")


def test_queryset_with_context():
    """TenantQuerySet with context auto-injects tenant_id filter."""
    with tenant_context(tenant_id=42):
        qs = TenantPost.objects.filter(status="draft")
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert '"tenant_id" = ' in where
        assert 42 in params
    print("  PASS: QuerySet with context — auto-filter")


def test_queryset_unscoped():
    """Unscoped QuerySet bypasses tenant filter even with context."""
    with tenant_context(tenant_id=42):
        qs = TenantPost.objects.unscoped().filter(status="draft")
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert '"tenant_id" = ' not in where
        assert 42 not in params
    print("  PASS: QuerySet unscoped bypasses filter")


def test_non_tenant_model_unaffected():
    """Non-tenant model is completely unaffected by tenant context."""
    with tenant_context(tenant_id=42):
        qs = NonTenantPost.objects.filter(title="hello")
        sql, params = qs._build_select()
        assert "tenant_id" not in sql
    print("  PASS: Non-tenant model unaffected")


# ── QuerySet Composition tests ────────────────────────────────────────────


def test_tenant_plus_softdelete_composition():
    """TenantMixin + SoftDeleteMixin compose correctly."""
    qs = TenantSoftPost.objects.filter(title="test")

    # Without tenant context — only soft delete filter
    clear_tenant()
    sql, params = qs._build_select()
    where = _where_clause(sql)
    assert "is_deleted" in where
    assert '"tenant_id" = ' not in where  # No tenant WHERE condition

    # With tenant context — both filters
    with tenant_context(tenant_id=7):
        sql2, params2 = qs._build_select()
        where2 = _where_clause(sql2)
        assert "is_deleted" in where2
        assert '"tenant_id" = ' in where2
        assert 7 in params2

    print("  PASS: TenantMixin + SoftDeleteMixin compose")


def test_composed_unscoped():
    """Unscoped on composed QuerySet bypasses tenant but keeps soft delete."""
    with tenant_context(tenant_id=7):
        qs = TenantSoftPost.objects.unscoped().filter(title="test")
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert "is_deleted" in where  # Soft delete still active
        assert '"tenant_id" = ' not in where  # Tenant bypassed
    print("  PASS: Composed unscoped keeps soft delete")


def test_composed_with_deleted():
    """with_deleted on composed QuerySet keeps tenant but removes soft delete."""
    with tenant_context(tenant_id=7):
        qs = TenantSoftPost.objects.with_deleted().filter(title="test")
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert "is_deleted" not in where  # Soft delete removed
        assert '"tenant_id" = ' in where  # Tenant still active
    print("  PASS: Composed with_deleted keeps tenant")


# ── Resolver tests ────────────────────────────────────────────────────────
#
# The resolvers' verification — membership, existence, suspension, parsing —
# is proven against a live table in test_tenant_resolvers_verified.py. These
# exercise each resolver's extraction with a status source that answers
# without a database, so a claim that reaches it is the thing under test.


class FakeRequest:
    def __init__(self, user=None, headers=None, path="/"):
        self.user = user
        self.headers = headers or {}
        self.path = path
        self.api_principal = None


async def _always_active(tenant_id: int) -> TenantStatus:
    return TenantStatus.ACTIVE


_TRUSTED = TenantVerifier(trusted_proxy=True, status=_always_active)


def test_resolve_from_user():
    """The user resolver reads the caller's own tenant from their identity."""
    resolver = make_user_resolver(status=_always_active)
    req = FakeRequest(user=SessionUser({"id": 1, "tenant_id": 42}))
    ref = run_async(resolver.resolve(req))
    assert ref is not None
    assert ref.tenant_id == 42

    # No user
    assert run_async(resolver.resolve(FakeRequest(user=None))) is None

    # A session naming no tenant of its own claims none.
    assert run_async(resolver.resolve(FakeRequest(user=SessionUser({"id": 1})))) is None

    # Real AnonymousUser → public (None), not a crash and not a fabricated
    # tenant. Locks the anonymous sentinel contract.
    assert run_async(resolver.resolve(FakeRequest(user=AnonymousUser()))) is None

    # A session tenant id that is not a row id is refused, not coerced.
    try:
        run_async(
            resolver.resolve(
                FakeRequest(user=SessionUser({"id": 1, "tenant_id": "42"}))
            )
        )
        assert False, "a non-int session tenant id must be refused"
    except TenantResolutionError:
        pass
    print("  PASS: make_user_resolver")


def test_resolve_from_header():
    """The header resolver reads X-Tenant-ID."""
    resolver = make_header_resolver(_TRUSTED)
    ref = run_async(resolver.resolve(FakeRequest(headers={"x-tenant-id": "42"})))
    assert ref is not None
    assert ref.tenant_id == 42

    # Missing header
    assert run_async(resolver.resolve(FakeRequest(headers={}))) is None

    # Non-integer header IS present but malformed → fail CLOSED (raise),
    # never silently return None (which would run the request unfiltered).
    try:
        run_async(resolver.resolve(FakeRequest(headers={"x-tenant-id": "abc"})))
        assert False, "malformed X-Tenant-ID must raise TenantResolutionError"
    except TenantResolutionError:
        pass
    print("  PASS: make_header_resolver")


def test_make_subdomain_resolver():
    """The subdomain resolver extracts the slug from the Host header."""
    lookup_map = {"acme": 42, "beta": 99}

    async def lookup(slug: str) -> int | None:
        return lookup_map.get(slug)

    resolver = make_subdomain_resolver(lookup, _TRUSTED)

    ref = run_async(resolver.resolve(FakeRequest(headers={"host": "acme.app.com"})))
    assert ref is not None
    assert ref.tenant_id == 42
    assert ref.slug == "acme"
    assert ref.kind is TenantKind.TENANT, "a subdomain must not name a kind"

    # Unknown slug: a claim that failed, refused — never a public request.
    try:
        run_async(resolver.resolve(FakeRequest(headers={"host": "unknown.app.com"})))
        assert False, "an unknown subdomain must be refused"
    except TenantResolutionError:
        pass

    # No subdomain
    assert run_async(resolver.resolve(FakeRequest(headers={"host": "app.com"}))) is None

    # Reserved subdomain
    assert (
        run_async(resolver.resolve(FakeRequest(headers={"host": "www.app.com"})))
        is None
    )
    print("  PASS: make_subdomain_resolver")


def test_resolve_from_url():
    """The URL resolver extracts from /t/{id}/... path."""
    resolver = make_url_resolver(_TRUSTED)
    ref = run_async(resolver.resolve(FakeRequest(path="/t/42/dashboard")))
    assert ref is not None
    assert ref.tenant_id == 42

    # No tenant prefix
    assert run_async(resolver.resolve(FakeRequest(path="/dashboard"))) is None

    # Non-integer id in a /t/ prefix → fail CLOSED (raise), not silent None.
    try:
        run_async(resolver.resolve(FakeRequest(path="/t/abc/dashboard")))
        assert False, "malformed tenant URL must raise TenantResolutionError"
    except TenantResolutionError:
        pass
    print("  PASS: make_url_resolver")


# ── inject_tenant_condition tests ─────────────────────────────────────────


def test_inject_tenant_condition_with_tenant():
    """inject_tenant_condition adds condition when tenant is active."""
    with tenant_context(tenant_id=42):
        conditions: list[str] = []
        params: list[object] = []
        inject_tenant_condition(TenantPost, conditions, params)
        assert len(conditions) == 1
        assert "tenant_id" in conditions[0]
        assert 42 in params
    print("  PASS: inject_tenant_condition with context")


def test_inject_tenant_condition_no_tenant():
    """inject_tenant_condition fails closed without context under TENANT_STRICT.

    The raw-SQL twin of TenantQuerySet's strict rule: no tenant means a
    never-matching condition, not every tenant's rows.
    """
    clear_tenant()
    conditions: list[str] = []
    params: list[object] = []
    inject_tenant_condition(TenantPost, conditions, params)
    assert conditions == ["1 = 0"], conditions
    assert len(params) == 0
    print("  PASS: inject_tenant_condition without context fails closed")


def test_inject_tenant_condition_non_tenant_model():
    """inject_tenant_condition is no-op for non-tenant models."""
    with tenant_context(tenant_id=42):
        conditions: list[str] = []
        params: list[object] = []
        inject_tenant_condition(NonTenantPost, conditions, params)
        assert len(conditions) == 0
    print("  PASS: inject_tenant_condition non-tenant model")


# ── Live DB tests ─────────────────────────────────────────────────────────


def test_live_tenant_filtering():
    """End-to-end: insert rows for two tenants, query only sees current tenant's."""

    async def run():
        db = Database(DB_URL, max_size=3)
        await db.connect()
        set_db(db)

        try:
            await create_table_for_model(TenantPost, db=db)
            await db.execute("DELETE FROM test_tenant_posts")

            # Insert posts for two tenants
            await db.execute(
                "INSERT INTO test_tenant_posts (tenant_id, title, status) VALUES ($1, $2, $3)",
                1,
                "Tenant 1 Post A",
                "published",
            )
            await db.execute(
                "INSERT INTO test_tenant_posts (tenant_id, title, status) VALUES ($1, $2, $3)",
                1,
                "Tenant 1 Post B",
                "draft",
            )
            await db.execute(
                "INSERT INTO test_tenant_posts (tenant_id, title, status) VALUES ($1, $2, $3)",
                2,
                "Tenant 2 Post C",
                "published",
            )

            # Verify SQL generation with context
            clear_tenant()
            qs_all = TenantPost.objects.filter()
            sql_all, _ = qs_all._build_select()
            where_all = _where_clause(sql_all)
            assert '"tenant_id" = ' not in where_all  # No filter

            with tenant_context(tenant_id=1):
                qs_t1 = TenantPost.objects.filter()
                sql_t1, params_t1 = qs_t1._build_select()
                where_t1 = _where_clause(sql_t1)
                assert '"tenant_id" = ' in where_t1
                assert 1 in params_t1

            # Execute queries via raw SQL to verify filtering works
            clear_tenant()
            all_rows = await db.query("SELECT * FROM test_tenant_posts")
            assert len(all_rows) == 3

            t1_rows = await db.query(
                "SELECT * FROM test_tenant_posts WHERE tenant_id = $1", 1
            )
            assert len(t1_rows) == 2

            t2_rows = await db.query(
                "SELECT * FROM test_tenant_posts WHERE tenant_id = $1", 2
            )
            assert len(t2_rows) == 1

            print("  PASS: Live tenant filtering")
        finally:
            await db.execute("DROP TABLE IF EXISTS test_tenant_posts CASCADE")
            await db.disconnect()

    run_async(run())


def test_live_ensure_tenant_table():
    """ensure_tenant_table() builds hyper_tenants from the Tenant Model.

    The Model is the only DDL authority for this table, so the schema it
    produces must carry every guarantee the table needs: a unique slug, an
    indexed self-referencing parent that clears on delete, and a JSONB
    settings column that defaults to an empty object for writers that omit it.
    """

    async def run():
        db = Database(DB_URL, max_size=3)
        await db.connect()
        set_db(db)

        try:
            from hyperdjango.tenancy import Tenant, ensure_tenant_table

            await db.execute("DROP TABLE IF EXISTS hyper_tenants CASCADE")
            await ensure_tenant_table(db)
            # Idempotent — a second call on an existing table is a no-op.
            await ensure_tenant_table(db)

            cols = {
                r["column_name"]: r
                for r in await db.query(
                    "SELECT column_name, data_type, is_nullable, column_default "
                    "FROM information_schema.columns WHERE table_schema = current_schema() "
                    "AND table_name = 'hyper_tenants'"
                )
            }
            assert set(cols) >= {
                "id",
                "name",
                "slug",
                "parent_id",
                "settings",
                "created_at",
                "updated_at",
            }, f"missing columns: {sorted(cols)}"
            assert cols["settings"]["data_type"] == "jsonb", (
                f"settings must be JSONB, got {cols['settings']['data_type']}"
            )
            assert cols["settings"]["is_nullable"] == "NO", "settings must be NOT NULL"
            assert "'{}'" in (cols["settings"]["column_default"] or ""), (
                f"settings needs a {{}} default, got {cols['settings']['column_default']}"
            )

            # slug UNIQUE and parent_id indexed.
            idx = await db.query(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = 'hyper_tenants'"
            )
            defs = [r["indexdef"] for r in idx]
            assert any("UNIQUE" in d and "slug" in d for d in defs), (
                f"slug must be unique: {defs}"
            )
            assert any("parent_id" in d for d in defs), (
                f"parent_id must be indexed: {defs}"
            )

            # parent_id is a self-FK that clears (not cascades) on delete.
            fks = await db.query(
                "SELECT CASE con.confdeltype WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL' WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT' WHEN 'd' THEN 'SET DEFAULT' END AS delete_rule "
                "FROM pg_catalog.pg_constraint con "
                "WHERE con.contype = 'f' "
                "AND con.conrelid = 'hyper_tenants'::regclass"
            )
            assert fks and all(r["delete_rule"] == "SET NULL" for r in fks), (
                f"parent_id must be ON DELETE SET NULL: {fks}"
            )

            await db.execute("DELETE FROM hyper_tenants")

            # A raw insert that omits settings must succeed on the default.
            await db.execute(
                "INSERT INTO hyper_tenants (name, slug) VALUES ($1, $2)", "Bare", "bare"
            )
            bare = await Tenant.objects.get(slug="bare")
            assert bare.settings == {}, f"expected empty dict, got {bare.settings!r}"

            # settings is a real dict field, not a JSON string.
            payload = {"tier": "gold", "limits": {"seats": 4}, "beta": True}
            t = await Tenant.objects.create(name="Acme", slug="acme", settings=payload)
            back = await Tenant.objects.get(id=t.id)
            assert isinstance(back.settings, dict), (
                f"settings must load as dict, got {type(back.settings).__name__}"
            )
            assert back.settings == payload, f"round-trip mismatch: {back.settings}"

            # slug is unique.
            duplicated = False
            try:
                await Tenant.objects.create(name="Acme 2", slug="acme")
            except Exception:
                duplicated = True
            assert duplicated, "duplicate slug must be refused"

            # Deleting a parent orphans the child rather than removing it.
            childed = await Tenant.objects.create(
                name="Team", slug="team", parent_id=t.id
            )
            await db.execute("DELETE FROM hyper_tenants WHERE id = $1", t.id)
            orphan = await Tenant.objects.get(id=childed.id)
            assert orphan.parent_id is None, f"expected NULL, got {orphan.parent_id}"

            print("  PASS: ensure_tenant_table Model-derived DDL")
        finally:
            await db.execute("DROP TABLE IF EXISTS hyper_tenants CASCADE")
            await db.disconnect()

    run_async(run())


def test_live_tenant_hierarchy():
    """End-to-end: hierarchical tenant CTE query."""

    async def run():
        db = Database(DB_URL, max_size=3)
        await db.connect()
        set_db(db)

        try:
            from hyperdjango.tenancy import ensure_tenant_table

            await ensure_tenant_table(db)
            await db.execute("DELETE FROM hyper_tenants")

            # Create hierarchy: Org(1) → Team(2) → Project(3)
            await db.execute(
                "INSERT INTO hyper_tenants (id, name, slug) VALUES ($1, $2, $3)",
                1,
                "Org",
                "org",
            )
            await db.execute(
                "INSERT INTO hyper_tenants (id, name, slug, parent_id) VALUES ($1, $2, $3, $4)",
                2,
                "Team",
                "team",
                1,
            )
            await db.execute(
                "INSERT INTO hyper_tenants (id, name, slug, parent_id) VALUES ($1, $2, $3, $4)",
                3,
                "Project",
                "project",
                2,
            )

            # Get hierarchy from project level — ordering must be deterministic
            # leaf→root (3 = leaf/self, then 2, then 1 = root).
            hierarchy = await get_tenant_hierarchy(db, 3)
            assert hierarchy == [3, 2, 1], f"leaf→root order expected, got {hierarchy}"

            # Order must be stable across repeated calls (no reliance on
            # database-chosen row order).
            for _ in range(5):
                assert await get_tenant_hierarchy(db, 3) == [3, 2, 1]

            # Get hierarchy from team level
            hierarchy2 = await get_tenant_hierarchy(db, 2)
            assert hierarchy2 == [2, 1], f"leaf→root order expected, got {hierarchy2}"

            # Root has only itself
            hierarchy3 = await get_tenant_hierarchy(db, 1)
            assert hierarchy3 == [1]

            print("  PASS: Tenant hierarchy CTE")
        finally:
            await db.execute("DROP TABLE IF EXISTS hyper_tenants CASCADE")
            await db.disconnect()

    run_async(run())


# ── TenantRef immutability ─────────────────────────────────────────────


def test_tenant_ref_frozen():
    """TenantRef is frozen — cannot be mutated."""
    ref = TenantRef(tenant_id=42)
    try:
        ref.tenant_id = 99
        assert False, "Should raise FrozenInstanceError"
    except AttributeError:
        pass
    print("  PASS: TenantRef is frozen")


# ── Middleware tests ──────────────────────────────────────────────────────


def test_middleware_sets_context():
    """TenantMiddleware sets tenant context and resets on exit."""
    from hyperdjango.response import Response

    async def handler(request):
        t = get_tenant()
        return Response.json({"tenant_id": t.tenant_id if t else None})

    mw = TenantMiddleware(resolve_tenant=lambda r: TenantRef(tenant_id=42))

    async def run():
        async def call_next(req):
            return await handler(req)

        resp = await mw(FakeRequest(), call_next)
        # After middleware, context should be reset
        assert get_tenant() is None
        return resp

    resp = run_async(run())
    assert resp.status == 200
    print("  PASS: Middleware sets and resets context")


def test_middleware_none_resolver():
    """Middleware with None resolver result sets no tenant."""
    mw = TenantMiddleware(resolve_tenant=lambda r: None)

    async def run():
        async def handler(req):
            assert get_tenant() is None
            return FakeRequest()  # dummy response

        return await mw(FakeRequest(), handler)

    run_async(run())
    print("  PASS: Middleware None resolver")


def test_middleware_bad_return_type():
    """Middleware FAILS CLOSED on a bad resolver return type.

    A resolver that returns a non-TenantRef, non-None value is a bug/ambiguity.
    The middleware must deny the request (403) rather than silently coerce to
    None and run the handler with NO tenant filter (cross-tenant exposure).
    """
    mw = TenantMiddleware(resolve_tenant=lambda r: 42)  # Returns int, not TenantRef

    async def run():
        async def handler(req):
            assert False, "handler must not run when resolution is ambiguous"

        return await mw(FakeRequest(), handler)

    try:
        run_async(run())
        assert False, "bad resolver return type must deny the request"
    except HTTPException as exc:
        assert exc.status_code == 403
    # Context must be clean afterwards.
    assert get_tenant() is None
    print("  PASS: Middleware fails closed on bad return type")


def test_middleware_resolution_error_denied():
    """A resolver raising TenantResolutionError → request denied (403), NOT unfiltered.

    Regression for the fail-OPEN bug: a bad X-Tenant-ID header used to coerce
    to None and expose data across tenants. It must now deny.
    """

    mw = TenantMiddleware(resolve_tenant=make_header_resolver(_TRUSTED))

    async def run():
        async def handler(req):
            assert False, "handler must not run on resolution failure"

        return await mw(FakeRequest(headers={"x-tenant-id": "not-an-int"}), handler)

    try:
        run_async(run())
        assert False, "malformed tenant claim must deny the request"
    except HTTPException as exc:
        assert exc.status_code == 403
    assert get_tenant() is None
    print("  PASS: Middleware denies on resolution failure")


# ── Count/Update/Delete with tenant ──────────────────────────────────────


def test_count_with_tenant():
    """_build_count includes tenant_id filter."""
    with tenant_context(tenant_id=5):
        qs = TenantPost.objects.filter(status="draft")
        sql, params = qs._build_count()
        where = _where_clause(sql)
        assert '"tenant_id" = ' in where
        assert 5 in params
    print("  PASS: COUNT with tenant filter")


def test_update_with_tenant():
    """_build_update includes tenant_id filter."""
    with tenant_context(tenant_id=5):
        qs = TenantPost.objects.filter(status="draft")
        sql, params = qs._build_update({"status": "published"})
        where = _where_clause(sql)
        assert '"tenant_id" = ' in where
        assert 5 in params
    print("  PASS: UPDATE with tenant filter")


def test_delete_with_tenant():
    """_build_delete includes tenant_id filter."""
    with tenant_context(tenant_id=5):
        qs = TenantPost.objects.filter(status="draft")
        sql, params = qs._build_delete()
        where = _where_clause(sql)
        assert '"tenant_id" = ' in where
        assert 5 in params
    print("  PASS: DELETE with tenant filter")


def test_select_for_update_with_tenant():
    """select_for_update + tenant filter both present."""
    with tenant_context(tenant_id=5):
        qs = TenantPost.objects.select_for_update().filter(status="draft")
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert '"tenant_id" = ' in where
        assert "FOR UPDATE" in sql
    print("  PASS: SELECT FOR UPDATE with tenant")


# ── Clone propagation ────────────────────────────────────────────────────


def test_unscoped_survives_chain():
    """_unscoped survives through filter().order_by().limit() chain."""
    with tenant_context(tenant_id=5):
        qs = TenantPost.objects.unscoped().filter(status="draft").order_by("title")
        qs._limit = 10
        sql, params = qs._build_select()
        where = _where_clause(sql)
        assert '"tenant_id" = ' not in where  # Still unscoped
        assert "ORDER BY" in sql
        assert "LIMIT" in sql
    print("  PASS: Unscoped survives filter chain")


# ── Live DB QuerySet execution ────────────────────────────────────────────


def test_live_queryset_execution():
    """End-to-end: actual QuerySet.all() execution with tenant filtering."""

    async def run():
        db = Database(DB_URL, max_size=3)
        await db.connect()
        set_db(db)

        try:
            await create_table_for_model(TenantPost, db=db)
            await db.execute("DELETE FROM test_tenant_posts")

            await db.execute(
                "INSERT INTO test_tenant_posts (tenant_id, title) VALUES ($1, $2)",
                1,
                "T1 Post",
            )
            await db.execute(
                "INSERT INTO test_tenant_posts (tenant_id, title) VALUES ($1, $2)",
                2,
                "T2 Post",
            )

            # Execute via actual QuerySet
            with tenant_context(tenant_id=1):
                posts = await TenantPost.objects.filter().all()
                assert len(posts) == 1
                assert posts[0].title == "T1 Post"
                assert posts[0].tenant_id == 1

            with tenant_context(tenant_id=2):
                posts = await TenantPost.objects.filter().all()
                assert len(posts) == 1
                assert posts[0].title == "T2 Post"

            # Count
            with tenant_context(tenant_id=1):
                count = await TenantPost.objects.filter().count()
                assert count == 1

            print("  PASS: Live QuerySet.all() + count() with tenant")
        finally:
            await db.execute("DROP TABLE IF EXISTS test_tenant_posts CASCADE")
            await db.disconnect()

    run_async(run())


def main():
    tests = [
        # TenantRef + Context
        test_tenant_ref_creation,
        test_context_set_get_clear,
        test_tenant_context_manager,
        test_tenant_context_nesting,
        test_tenant_context_thread_isolation,
        test_tenant_ref_frozen,
        # TenantQuerySet
        test_queryset_no_context_fails_closed,
        test_queryset_no_context_nonstrict_opt_out,
        test_create_refuses_forged_tenant_in_context,
        test_update_refuses_other_tenant,
        test_create_no_context_strict_raises,
        test_create_no_context_explicit_id_through_unscoped,
        test_cache_key_one_template_per_scope_mode,
        test_queryset_with_context,
        test_queryset_unscoped,
        test_non_tenant_model_unaffected,
        # Composition
        test_tenant_plus_softdelete_composition,
        test_composed_unscoped,
        test_composed_with_deleted,
        # Resolvers
        test_resolve_from_user,
        test_resolve_from_header,
        test_make_subdomain_resolver,
        test_resolve_from_url,
        # Middleware
        test_middleware_sets_context,
        test_middleware_none_resolver,
        test_middleware_bad_return_type,
        test_middleware_resolution_error_denied,
        # Admin injection
        test_inject_tenant_condition_with_tenant,
        test_inject_tenant_condition_no_tenant,
        test_inject_tenant_condition_non_tenant_model,
        # Count/Update/Delete
        test_count_with_tenant,
        test_update_with_tenant,
        test_delete_with_tenant,
        test_select_for_update_with_tenant,
        # Clone propagation
        test_unscoped_survives_chain,
        # Live DB
        test_live_queryset_execution,
        test_live_tenant_filtering,
        test_live_ensure_tenant_table,
        test_live_tenant_hierarchy,
    ]

    passed = 0
    failed = 0
    errors = []

    print(f"\n{'=' * 60}")
    print("Multi-Tenant System Tests")
    print(f"{'=' * 60}\n")

    for test in tests:
        try:
            test()
            passed += 1
        except Exception as e:
            import traceback

            failed += 1
            errors.append((test.__name__, str(e)))
            traceback.print_exc()
            print(f"  FAIL: {test.__name__}: {e}")

    print(f"\n{'=' * 60}")
    print(f"Results: {passed} passed, {failed} failed out of {len(tests)}")
    if errors:
        print("\nFailures:")
        for name, err in errors:
            print(f"  - {name}: {err}")
    print(f"{'=' * 60}\n")

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
