"""
Multi-tenant and hierarchical ownership — zero-intrusion architecture.

Opt-in via TenantMixin: adds tenant_id field + auto-scoped QuerySet.
No changes needed for non-tenant apps. All queries auto-filtered when
tenant context is active (set by TenantMiddleware).

Usage:
    # models.py — one mixin
    from hyperdjango.tenancy import TenantMixin

    class Post(TenantMixin, Model):
        class Meta:
            table = "posts"
        title: str = Field()

    # app.py — one middleware; the resolver verifies every tenant it returns
    from hyperdjango.tenancy import TenantMiddleware, make_user_resolver
    app.use(TenantMiddleware(resolve_tenant=make_user_resolver()))

    # That's it. All Post queries auto-scoped to current tenant.
    # Admin auto-filtered. tenant_id auto-set on save.

    # Escape hatch for cross-tenant queries:
    all_posts = await Post.objects.unscoped().all()

    # Background tasks with explicit tenant:
    from hyperdjango.tenancy import tenant_context
    with tenant_context(tenant_id=42):
        posts = await Post.objects.all()  # scoped to tenant 42

    # Optional tenant table (hierarchical org → team → project rows):
    from hyperdjango.tenancy import Tenant, ensure_tenant_table
    await ensure_tenant_table()
    org = await Tenant.objects.create(name="Acme", slug="acme")
"""

import inspect
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from time import monotonic
from typing import ClassVar

from hyperdjango._hyperdjango_native import _time_utc_datetime as utc_now
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.conf import get_setting
from hyperdjango.constraints import Check
from hyperdjango.database import get_db
from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import HTTPException
from hyperdjango.expressions import Q
from hyperdjango.extensions import (
    Registry,
    require_async_callable,
    require_sync_callable,
)
from hyperdjango.hierarchy import HIERARCHY_MAX_DEPTH
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.keyset import keyset_batches
from hyperdjango.logging import logger
from hyperdjango.middleware.ordering import (
    IdentityEstablisher,
    MiddlewareOrder,
    TenantEstablisher,
)
from hyperdjango.migrations import provision_tables
from hyperdjango.mixins import QUERYSET_MIXIN_HOOKS, TimestampMixin
from hyperdjango.models import (
    Field,
    Model,
    _resolve_value,
    row_id_ceiling,
)
from hyperdjango.mrobind import (
    PerClassHooks,
    bind_mro_successors,
    compile_hooks_per_class,
    register_per_class_hooks,
)
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.query import QuerySet, RowScopeWriteRefused
from hyperdjango.request import Request
from hyperdjango.security import SecurityEvent, get_security_log
from hyperdjango.sqlident import qi
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.telemetry import note_active_tenant
from hyperdjango.tenantref import (  # noqa: F401  — the tenant context is re-exported here
    UNSCOPED_COLUMNS,
    InheritTenant,
    TenantColumns,
    TenantKey,
    TenantKind,
    TenantRef,
    _current_tenant,
    active_tenant_key,
    clear_tenant,
    context_in_tenant,
    current_org_ref,
    get_tenant,
    set_tenant,
    site_context,
    tenant_context,
    tenant_key_params,
)
from hyperdjango.threadstate import thread_slot
from hyperdjango.timeline import StatusEvent, StatusTimelineMixin, get_timeline
from hyperdjango.validation.core.model import owned_store
from hyperdjango.where import WhereNode

#: Names no tenant may take as its slug. A slug is a DNS label as soon as a
#: deployment resolves tenants by subdomain, and these labels already name the
#: deployment's own hosts: a tenant called ``www`` or ``api`` would be served
#: on — or would shadow — a host that is not theirs. They are refused when the
#: slug is WRITTEN (the field's pattern and the table's CHECK), and a request
#: arriving on one of them is the deployment's own host, not a tenant claim.
RESERVED_TENANT_SLUGS: frozenset[str] = immortal(
    frozenset(
        {
            "admin",
            "api",
            "app",
            "assets",
            "auth",
            "cdn",
            "dashboard",
            "docs",
            "ftp",
            "help",
            "imap",
            "login",
            "mail",
            "media",
            "pop",
            "smtp",
            "static",
            "status",
            "support",
            "www",
        }
    )
)

#: The longest a slug may be: one DNS label.
TENANT_SLUG_MAX_LENGTH = 63

#: The grammar of a tenant slug, declared once and read by BOTH enforcers — the
#: validation engine on ``Tenant.slug`` (``Field(pattern=...)``, after the
#: engine has stripped and lower-cased the value) and the table's CHECK. A
#: lower-case DNS label (letters, digits, inner hyphens) that is not one of the
#: reserved names. Written in the regular-expression dialect Python and
#: PostgreSQL's advanced expressions share: ``\A``/``\Z`` anchors, a
#: non-capturing negative lookahead, bounded repetition.
#:
#: Lower case is what makes the slug's UNIQUE constraint a case-insensitive
#: one: every stored slug equals its own ``lower()``, so ``Acme`` and ``acme``
#: are the same row key and the second is refused by the index — hosts are not
#: case-sensitive, and neither may be the name a host resolves to.
TENANT_SLUG_PATTERN: str = immortal(
    r"\A(?!(?:"
    + "|".join(sorted(RESERVED_TENANT_SLUGS))
    + r")\Z)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z"
)

#: The status timeline a tenant's suspension is recorded on. Suspension is an
#: event with a start, an optional end, an actor and a reason — the one
#: authority every resolver reads — never a boolean on the tenant row.
TENANT_ENTITY_TYPE = "tenant"
TENANT_LIFECYCLE = "lifecycle"
TENANT_SUSPENDED = "suspended"

#: How many ancestors a tenant chain may have before it is refused as too deep.
#: The recursive query that walks it stops here whatever the data says, so a
#: chain the writers failed to keep acyclic — or one grown absurdly deep — ends
#: the query at a bound instead of holding a connection until the statement
#: timeout. The platform's one hierarchy bound, the same number the table's
#: guard trigger refuses a deeper write at.
TENANT_HIERARCHY_MAX_DEPTH = HIERARCHY_MAX_DEPTH

ORG_TENANT_TYPE = TenantKind.ORGANIZATION
"""The kind every organization-scoped context carries.

Named here rather than in the organizations package so the core resolvers and
readers below can recognise an organization tenant without importing it.
"""


class TenantKindMismatch(Exception):
    """Two readers of the active tenant were given different kinds of answer.

    Raised where a caller asks for one kind of scope and the request is
    operating inside another — a query on a model scoped by organizations run
    under a plain tenant context, or an organization id asked of a request the
    resolver scoped to a team. Both are the same mistake: an id from one table
    being used as an id from another.

    It is an error and not a fallback because both available answers are
    wrong. Serving the caller the other kind's id filters one table by another
    table's ids; falling back to the session's organization attributes the work
    to a scope the rows did not come from. There is no answer to guess, so the
    request is refused and the caller is told which two kinds disagreed.
    """

    def __init__(self, expected: TenantKind, actual: TenantKind):
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"tenant kind mismatch: this scope needs a tenant of kind "
            f"{expected.value!r}, the active context is of kind {actual.value!r}"
        )


class TenantResolutionError(Exception):
    """Raised when tenant resolution fails or is ambiguous.

    A resolution *failure* is NOT the same as "this request has no tenant".
    Resolvers return ``None`` to mean "explicitly public — no tenant scoping
    applies" (the zero-intrusion guarantee). They raise
    ``TenantResolutionError`` when the request *claimed* a tenant that could
    not be resolved (e.g. an unparseable ``X-Tenant-ID`` header).

    The middleware treats this as a fail-CLOSED signal: the request is denied
    rather than silently run with NO tenant filter — which would otherwise
    leak data across tenants.
    """


class TenantWriteRefused(RowScopeWriteRefused):
    """A write of a ``TenantMixin`` row that would land outside its tenant.

    Raised by the ORM for every writer — ``save()``, ``delete()``,
    ``bulk_create()``, ``update()``, ``bulk_update()``, ``transition()``, a
    versioned or soft-delete change — when the row's tenant and the write's
    disagree: a create naming a tenant other than the active one, a create
    naming any tenant with no context outside ``Model.objects.unscoped()``, a
    save or delete of a row that belongs to another tenant, or a write that
    changes ``tenant_id``. A ``PermissionError`` (403).
    """


class TenantReadRefused(PermissionError):
    """A read of one ``TenantMixin`` row by key from another tenant's context.

    Raised by ``refresh_from_db()`` and ``VersionedMixin.get_history()`` when
    the instance's row belongs to a tenant other than the active one — an
    object carried across from another tenant. A ``PermissionError`` (403).
    """


class TenantHierarchyError(Exception):
    """A tenant parent chain READ that is a cycle or too deep, or a
    re-parenting of a tenant that does not exist.

    Raised by a read of a chain that is a cycle anyway (written with the
    table's guard disabled, or before it existed) or that passes
    :data:`TENANT_HIERARCHY_MAX_DEPTH`: refused rather than answered, since a
    truncated chain is a wrong answer and an endless one is a connection held
    until the statement timeout. A WRITE that would close a cycle or pass the
    bound is refused by the table itself (``Meta.acyclic_parent``), as
    :class:`~hyperdjango.hierarchy.HierarchyCycleError` /
    :class:`~hyperdjango.hierarchy.HierarchyDepthError`, whoever writes.
    """


class TenantConfigurationError(ValueError):
    """A resolver was constructed in a shape that cannot verify its claims.

    Raised at construction — application start — never on a request: a
    resolver that would trust whatever tenant a client names is refused before
    it can serve anything.
    """


def request_org_id(request) -> int | None:
    """The organization a request acts inside, or None when it acts inside none.

    The ONE authority for that question. Precedence, most specific first:

    1. An organization-owned API key's principal — the key names its
       organization and no context can override it.
    2. The organization this request RESOLVED to, from the tenant context the
       resolver established. Under the multi-membership shape a caller may act
       in a non-active membership by claiming it, and the claim is verified
       against the caller's memberships before it becomes a context, so this is
       authenticated state and not a client-supplied header.
    3. The session's active organization, for a request that resolved no
       organization of its own.

    Step 2 is the one every caller used to omit. Without it a claimed request
    reads one organization's rows while being rate-limited, plan-tiered,
    metered and attributed against another — so one organization's plan can
    throttle work done in a second, and the second's paid tier is unreachable
    without a session switch.

    A request scoped to a tenant of some OTHER kind — a team, a plain tenant —
    has no organization of its own, and step 3 must not answer for it. Its rows
    come from that other scope, so handing back the session's organization
    attributes the work to a scope the rows did not come from: the same
    disagreement step 2 exists to remove, arriving by the other door. When the
    session has no organization either there is nothing to disagree about and
    the answer is None; when it has one, the two readers genuinely differ and
    :class:`TenantKindMismatch` refuses rather than picking.
    """
    principal = request.api_principal
    if principal is not None and principal.org_id is not None:
        return principal.org_id

    session_org = _session_org_id(request)
    tenant = _current_tenant.get()
    if tenant is None:
        return session_org
    if tenant.is_organization:
        return tenant.tenant_id
    if session_org is None:
        return None
    raise TenantKindMismatch(TenantKind.ORGANIZATION, tenant.kind)


def _session_org_id(request) -> int | None:
    """The organization the caller's session is active in, or None."""
    user = request.user
    if user is None:
        return None
    return user.org_id


# ── Per-tenant background work ────────────────────────────────────────────

#: The rows of one kind of tenant: a queryset whose ``id`` is the tenant id.
#: :func:`for_each_tenant` walks it in id order a page at a time
#: (:func:`hyperdjango.keyset.keyset_batches`), so a sweep over any number of
#: tenants holds one page at a time and a tenant created or removed mid-sweep
#: never shifts the pages after it. Called once per sweep, so a filter it
#: applies is read when the sweep starts.
type TenantRows = Callable[[], QuerySet]

#: Which of a page of tenant ids are out of service (suspended, deactivated)
#: and so take no background work.
type TenantHeldIds = Callable[[list[int]], Awaitable[set[int]]]


@dataclass(frozen=True, slots=True)
class TenantSource:
    """Where the tenants of one :class:`TenantKind` are enumerated from.

    Registered per kind with :func:`register_tenant_source`. The tenancy layer
    registers :attr:`TenantKind.TENANT` (``hyper_tenants`` and its suspension
    timeline); the organizations layer registers
    :attr:`TenantKind.ORGANIZATION` (``hyper_organizations`` and its
    lifecycle). An application whose tenants are rows of its own registers its
    own.
    """

    rows: TenantRows
    held: TenantHeldIds

    def __post_init__(self) -> None:
        if not callable(self.rows) or inspect.iscoroutinefunction(self.rows):
            raise TenantConfigurationError(
                "TenantSource(rows=...) takes a plain function returning the "
                "tenants' queryset, e.g. lambda: Shop.objects"
            )
        require_async_callable(self.held, owner="TenantSource", param="held")


_tenant_sources: Registry[TenantKind, TenantSource] = Registry(
    subject="tenant source", call="register_tenant_source"
)


def register_tenant_source(
    kind: TenantKind, source: TenantSource, *, replace: bool = False
) -> TenantSource:
    """Declare where :func:`for_each_tenant` enumerates tenants of ``kind``."""
    if not isinstance(kind, TenantKind):
        raise TenantConfigurationError(
            f"register_tenant_source takes a TenantKind, got {kind!r}."
        )
    return _tenant_sources.register(kind, source, replace=replace)


class TenantSweepError(RuntimeError):
    """A per-tenant sweep that cannot run as asked.

    Raised before any tenant is visited: a sweep started inside a tenant
    context (work meant for every tenant, reached from inside one tenant's
    request or task), or a kind no source is registered for.
    """


#: The most tenants one page of a sweep reads.
TENANT_SWEEP_PAGE_MAX = 1000

_sweep_total = _tel_metrics.CounterVec(
    "hyperdjango_tenant_sweep_total",
    "Per-tenant background work by outcome: 'ok', 'failed' (the work raised; "
    "the other tenants still ran) or 'skipped' (the tenant is out of service)",
    label_names=("result",),
)
_SWEEP_OK = immortal(("ok",))
_SWEEP_FAILED = immortal(("failed",))
_SWEEP_SKIPPED = immortal(("skipped",))


@dataclass(slots=True)
class TenantSweep[R]:
    """What one :func:`for_each_tenant` did, tenant by tenant.

    ``results`` maps each tenant the work completed in to what it returned;
    ``failures`` each tenant whose work raised to the exception. ``skipped``
    counts the tenants passed over as out of service.
    """

    kind: TenantKind
    results: dict[int, R] = field(default_factory=dict)
    failures: dict[int, Exception] = field(default_factory=dict)
    skipped: int = 0


pin_class(TenantSweep)


async def for_each_tenant[R](
    work: Callable[[TenantRef], Awaitable[R]],
    *,
    kind: TenantKind = TenantKind.TENANT,
    page_size: int = 100,
    include_out_of_service: bool = False,
) -> TenantSweep[R]:
    """Run ``work`` once inside each tenant of ``kind``'s context.

    The platform's one shape for background work that concerns every tenant —
    a scheduled job, a queued job, a management command. Each tenant's run
    happens inside ``tenant_context(tenant_id, kind=kind)``, so everything it
    reads is scoped to that tenant, everything it creates is stamped with it,
    and nothing it writes can land in another (the ORM refuses the write by
    name). ``work`` receives the :class:`TenantRef` in effect.

    - Bounded: tenants are read ``page_size`` at a time by keyset paging over
      the kind's :class:`TenantSource`, one page held at once.
    - Isolated: a tenant whose work raises is logged, counted and recorded in
      :attr:`TenantSweep.failures`; the sweep carries on with the next tenant.
      (``BaseException`` — a cancellation — still stops it.)
    - In service only: tenants the source reports out of service (suspended,
      deactivated) are skipped unless ``include_out_of_service``.

    Refused inside a tenant context (:class:`TenantSweepError`): work for
    every tenant reached from inside ONE tenant's request or task would act on
    the others' rows from that tenant's authority. Enqueue a sweep as a
    durable or in-process task with ``tenant=None``; to fan the work out,
    enqueue one task per tenant from ``work`` — the enqueue inherits the
    tenant ``work`` runs in.
    """
    require_async_callable(work, owner="for_each_tenant", param="work")
    if not isinstance(kind, TenantKind):
        raise TenantConfigurationError(
            f"for_each_tenant(kind=...) takes a TenantKind, got {kind!r}."
        )
    if type(page_size) is not int or not 1 <= page_size <= TENANT_SWEEP_PAGE_MAX:
        raise ValueError(
            f"for_each_tenant(page_size=...) is between 1 and "
            f"{TENANT_SWEEP_PAGE_MAX}, got {page_size!r}."
        )
    active = get_tenant()
    if active is not None:
        raise TenantSweepError(
            f"for_each_tenant runs work in every {kind.value} tenant and was "
            f"called inside the context of tenant {active.tenant_id}; start it "
            f"with no tenant active (a task enqueued with tenant=None)."
        )
    source = _tenant_sources.get(kind)
    if source is None:
        raise TenantSweepError(
            f"No tenant source is registered for kind {kind.value!r}; "
            f"register_tenant_source(TenantKind.{kind.name}, ...) names where "
            f"its tenants are listed."
        )
    sweep: TenantSweep[R] = TenantSweep(kind)
    batches = keyset_batches(source.rows().values("id"), ordering="id", size=page_size)
    async for rows in batches:
        ids = [int(row["id"]) for row in rows]
        held = set() if include_out_of_service else await source.held(ids)
        for tenant_id in ids:
            if tenant_id in held:
                sweep.skipped += 1
                _sweep_total.inc_tuple(_SWEEP_SKIPPED)
                continue
            with tenant_context(tenant_id, kind=kind) as ref:
                try:
                    sweep.results[tenant_id] = await work(ref)
                # blind-except: one tenant's failure is that tenant's — logged,
                # counted and returned in sweep.failures — and must not stop
                # the work every other tenant is owed.
                except Exception as exc:
                    sweep.failures[tenant_id] = exc
                    _sweep_total.inc_tuple(_SWEEP_FAILED)
                    logger.exception(
                        "per-tenant work failed in tenant {tenant_id} (kind {kind})",
                        kind=kind.value,
                        tenant_id=tenant_id,
                    )
                    continue
            _sweep_total.inc_tuple(_SWEEP_OK)
    return sweep


# ── TenantQuerySet (auto-filters by tenant_id) ───────────────────────────

#: The tenant clause, its identifier quoted once here rather than per query —
#: ``qi``'s memo stores ordinary strings every thread would take a reference to
#: on every call. See ``hyperdjango.mixins._NOT_DELETED_CLAUSE``.
_TENANT_CLAUSE: str = immortal(qi("tenant_id") + " = {}")

#: The compiled-SQL key part of a query scoped to a tenant — the same for every
#: tenant, since the tenant id is bound rather than written into the SQL.
_SCOPED_KEY: tuple[str, str] = immortal(("t", "scoped"))


class TenantQuerySet(QuerySet):
    """QuerySet that auto-injects WHERE tenant_id = $N from context.

    Mirrors SoftDeleteQuerySet pattern exactly:
    - _build_where_tree() adds tenant condition when context is active
    - _clone() propagates _unscoped state
    - .unscoped() bypasses filtering for cross-tenant queries

    Fail CLOSED (TENANT_STRICT, default True): when no tenant context is active
    and the query is not .unscoped(), a never-match condition is injected so the
    query returns ZERO rows instead of every tenant's data. Cross-tenant access
    (CLI, migrations, admin, background jobs) must be explicit via .unscoped().
    Set TENANT_STRICT=False for fail-open "no context → global" behaviour,
    intended only for non-security multi-tenant apps.

    Its hooks reach their MRO successor through a class attribute bound at
    class creation rather than a zero-argument ``super()``, whose closure cell
    every thread would load per query — see
    :class:`hyperdjango.mixins.SoftDeleteQuerySet`.
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        bind_mro_successors(cls, TenantQuerySet, QUERYSET_MIXIN_HOOKS)
        compile_hooks_per_class(cls)

    def __init__(self, *args, unscoped: bool = False, **kwargs):
        type(self)._TenantQuerySet_next_init(self, *args, **kwargs)
        self._unscoped = unscoped

    def _clone(self, **kwargs):
        qs = type(self)._TenantQuerySet_next_clone(self, **kwargs)
        qs._unscoped = self._unscoped
        return qs

    def unscoped(self):
        """Bypass tenant filtering for cross-tenant queries.

        Usage:
            all_posts = await Post.objects.unscoped().all()
        """
        qs = self._clone()
        qs._unscoped = True
        return qs

    def _tenant_scope(self):
        """Resolve how this query is scoped: 'unscoped' | ('scoped', tenant) | 'empty'.

        'empty' (TENANT_STRICT + no active tenant) fails closed — the caller
        injects a never-match condition so no cross-tenant rows can leak.

        When the model declares which KIND of tenant owns its rows, the active
        context must be that kind. A model whose ``tenant_id`` holds
        organization ids, filtered by a plain tenant id, compares one table's
        ids against another's — a query that looks scoped, returns rows, and
        returns somebody else's. That is refused rather than answered.
        """
        if self._unscoped:
            return "unscoped"
        tenant = get_tenant()
        if tenant is not None:
            expected = self._model.tenant_kind
            if expected is not None and tenant.kind is not expected:
                raise TenantKindMismatch(expected, tenant.kind)
            return ("scoped", tenant)
        # A tenant-scoped model queried with NO active tenant. Fail closed unless
        # the app explicitly opted out of strict tenancy.
        return "empty" if get_setting("TENANT_STRICT") else "unscoped"

    def _build_where_tree(self, table_alias=None, join_aliases=None):
        """Inject tenant_id filter (or a never-match, when strict + no context)."""
        root = type(self)._TenantQuerySet_next_build_where_tree(
            self, table_alias, join_aliases
        )
        scope = self._tenant_scope()
        if isinstance(scope, tuple):  # ('scoped', tenant)
            template = (
                f"{qi(table_alias)}.{_TENANT_CLAUSE}" if table_alias else _TENANT_CLAUSE
            )
            root.children.append(
                WhereNode(template=template, bind_values=[scope[1].tenant_id])
            )
        elif scope == "empty":
            # Fail closed: no active tenant → match nothing (no param needed).
            root.children.append(WhereNode(template="1 = 0", bind_values=[]))
        return root

    def _mixin_cache_key(self):
        scope = self._tenant_scope()
        # Scoped / unscoped / strict-empty compile three different WHEREs, so
        # the compiled-SQL key tells them apart. WHICH tenant a scoped query
        # names is a bound value, not part of the SQL: every tenant shares one
        # compiled template (the result cache keys by the bound values).
        key = _SCOPED_KEY if isinstance(scope, tuple) else ("t", scope)
        return key + type(self)._TenantQuerySet_next_mixin_cache_key(self)

    def _collect_mixin_params(self, params):
        type(self)._TenantQuerySet_next_collect_mixin_params(self, params)
        scope = self._tenant_scope()
        if isinstance(scope, tuple):  # ('scoped', tenant) — 'empty' adds no param
            params.append(scope[1].tenant_id)


bind_mro_successors(TenantQuerySet, TenantQuerySet, QUERYSET_MIXIN_HOOKS)

# Compiled per composed class, for the reason given at
# ``hyperdjango.mixins.SoftDeleteQuerySet``'s registration. ``_scope`` is the
# class's own ``_tenant_scope`` — its compiled copy, or an override — bound as
# a global so the hooks reach it without reading an attribute either.
register_per_class_hooks(
    PerClassHooks(
        owner=TenantQuerySet,
        sources={
            "__init__": (
                "def __init__(self, *args, unscoped=False, **kwargs):\n"
                "    _next(self, *args, **kwargs)\n"
                "    self._unscoped = unscoped\n"
            ),
            "_clone": (
                "def _clone(self, **kwargs):\n"
                "    qs = _next(self, **kwargs)\n"
                "    qs._unscoped = self._unscoped\n"
                "    return qs\n"
            ),
            "_tenant_scope": (
                "def _tenant_scope(self):\n"
                "    if self._unscoped:\n"
                "        return 'unscoped'\n"
                "    tenant = get_tenant()\n"
                "    if tenant is not None:\n"
                "        expected = self._model._tenant_kind_value\n"
                "        if expected is not None and tenant.kind != expected:\n"
                "            raise TenantKindMismatch(TenantKind(expected), tenant.kind)\n"
                "        return ('scoped', tenant)\n"
                "    return 'empty' if get_setting('TENANT_STRICT') else 'unscoped'\n"
            ),
            "_build_where_tree": (
                "def _build_where_tree(self, table_alias=None, join_aliases=None):\n"
                "    root = _next(self, table_alias, join_aliases)\n"
                "    scope = _scope(self)\n"
                "    if isinstance(scope, tuple):\n"
                "        template = (\n"
                "            f'{qi(table_alias)}.{_TENANT_CLAUSE}'\n"
                "            if table_alias\n"
                "            else _TENANT_CLAUSE\n"
                "        )\n"
                "        root.children.append(\n"
                "            WhereNode(template=template, bind_values=[scope[1].tenant_id])\n"
                "        )\n"
                "    elif scope == 'empty':\n"
                "        root.children.append(WhereNode(template='1 = 0', bind_values=[]))\n"
                "    return root\n"
            ),
            "_mixin_cache_key": (
                "def _mixin_cache_key(self):\n"
                "    scope = _scope(self)\n"
                "    key = _SCOPED_KEY if isinstance(scope, tuple) else ('t', scope)\n"
                "    return key + _next(self)\n"
            ),
            "_collect_mixin_params": (
                "def _collect_mixin_params(self, params):\n"
                "    _next(self, params)\n"
                "    scope = _scope(self)\n"
                "    if isinstance(scope, tuple):\n"
                "        params.append(scope[1].tenant_id)\n"
            ),
        },
        namespace={
            "qi": qi,
            "WhereNode": WhereNode,
            "get_tenant": get_tenant,
            "get_setting": get_setting,
            "TenantKindMismatch": TenantKindMismatch,
            "TenantKind": TenantKind,
            "_TENANT_CLAUSE": _TENANT_CLAUSE,
            "_SCOPED_KEY": _SCOPED_KEY,
        },
        peers={"_scope": "_tenant_scope"},
    )
)


# ── TenantMixin (one-line model opt-in) ───────────────────────────────────


class TenantMixin(Model):
    """Add multi-tenant isolation to a model. One mixin, fully automatic.

    Adds a tenant_id field and auto-scoped QuerySet. All queries through
    Model.objects automatically filter by the current tenant when a tenant
    context is active (set by TenantMiddleware or tenant_context()).

    Usage:
        class Post(TenantMixin, Model):
            class Meta:
                table = "posts"
            title: str = Field()

        # All queries auto-scoped:
        posts = await Post.objects.filter(status="published").all()
        # SQL: SELECT ... FROM posts WHERE tenant_id = $1 AND status = $2

        # Escape hatch:
        all_posts = await Post.objects.unscoped().all()

    Composes with other mixins via MRO:
        class Post(TenantMixin, SoftDeleteMixin, TimestampMixin, Model):
            # Gets: tenant filtering + soft delete + timestamps

    ``tenant_kind`` declares which kind of tenant owns these rows, when the
    model is only ever scoped by one:

        class Invoice(TenantMixin, TimestampMixin, Model):
            tenant_kind: ClassVar[TenantKind | None] = TenantKind.ORGANIZATION

    It is a ``ClassVar``: a statement ABOUT the rows, not one of them, and the
    model metaclass builds no column for a ``ClassVar`` annotation.

    The declaration is what lets the ORM read the same typed fact the
    organization readers do. ``tenant_id`` holding organization ids while the
    active context names a plain tenant compares one table's ids against
    another's — a query that looks scoped and returns somebody else's rows —
    and a model that has said which kind it means gets
    :class:`TenantKindMismatch` instead of those rows.

    Left as ``None``, the model is scoped by whichever tenant is active and
    makes no claim about what that id names.
    """

    class Meta:
        abstract = True

    _queryset_class = TenantQuerySet

    tenant_kind: ClassVar[TenantKind | None] = None

    #: ``tenant_kind``'s value as a plain string, fixed when the class statement
    #: ran. The scope check reads THIS off the model per query: the enum member
    #: is an instance of a mutable class, and on the free-threaded build a class
    #: attribute holding one never specialises when read off the class, so the
    #: read runs the generic path and locks the model class every query reads.
    #: A string is an instance of an immutable type and its read specialises.
    _tenant_kind_value: ClassVar[str | None] = None

    tenant_id: int = Field(index=True)

    #: ``tenant_id`` scopes every row: the ORM matches it in the WHERE of every
    #: instance UPDATE and DELETE, never SETs it, refuses a set-based write
    #: that names it, and stamps it on every INSERT (``_scope_insert``).
    _row_scope_column: ClassVar[str | None] = "tenant_id"

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        kind = cls.tenant_kind
        cls._tenant_kind_value = None if kind is None else immortal(str(kind.value))

    def _scope_insert(self, operator: bool) -> None:
        """Stamp the active tenant on a row about to be created, or refuse it.

        The one rule every insert path follows — ``save()``, a versioned first
        version, ``bulk_create`` — because it is called by the ORM on each of
        them rather than by a ``pre_save`` receiver, which ``bulk_create``
        never fired:

        - Inside a tenant context the row belongs to that tenant. A row that
          names no tenant is stamped with it; a row that names ANOTHER tenant
          (a forged ``tenant_id`` in a request body, a stale object) is
          refused by name rather than silently rewritten, and a context of the
          wrong kind for the model is refused as a read would be.
        - With no tenant context a row may name its tenant only through the
          explicit cross-tenant verb, ``Model.objects.unscoped()`` (``create``,
          ``get_or_create``, ``bulk_create``), and then it must name one.
          Otherwise, under ``TENANT_STRICT``, it is refused: code that meant to
          write inside a tenant but ran outside its context must not choose
          the owner itself. ``tenant_context(tid)`` is the other way to write
          into a tenant.
        """
        explicit = self.tenant_id
        owner = _insert_owner(type(self), explicit, operator, "unscoped()")
        if explicit is None and owner is not None:
            owned_store(type(self))(self, "tenant_id", owner)

    @classmethod
    def _insert_scope_value(
        cls, explicit: int | None, operator: bool, verb: str = "unscoped()"
    ) -> int | None:
        """The tenant a row created from raw values belongs to, or a refusal.

        :meth:`_scope_insert`'s rule (:func:`_insert_owner`) for a writer that
        holds the row's values rather than an instance — ``loaddata``.
        """
        return _insert_owner(cls, explicit, operator, verb)

    def _row_scope_value(self) -> int | None:
        """The tenant an instance UPDATE or DELETE of this row must match.

        The row's tenant is the one it was read (or created) in; the
        instance's ``tenant_id`` must still say so — the column is not
        updatable. Inside a tenant context that tenant must be the active one:
        an object read through ``unscoped()`` from another tenant cannot be
        saved or deleted from this one. With no context the write is matched
        against the row's own tenant, so it lands on that row and nowhere else.
        """
        current = _resolve_value(self.tenant_id)
        loaded = self._hyper_loaded
        row = current if loaded is None else loaded.get("tenant_id", current)
        if current != row:
            raise TenantWriteRefused(
                f"{type(self).__name__}.tenant_id is not updatable: the row "
                f"belongs to tenant {row!r}, the instance names {current!r}"
            )
        tenant = get_tenant()
        if tenant is None:
            return row
        _require_write_kind(type(self), tenant)
        if row != tenant.tenant_id:
            raise TenantWriteRefused(
                f"{type(self).__name__} row belongs to tenant {row!r}, not the "
                f"active tenant {tenant.tenant_id}"
            )
        return row

    def _row_scope_read_value(self) -> int | None:
        """The tenant a read of this row by key (a refresh, a history) matches.

        The tenant the row was read in — not the instance's ``tenant_id``,
        which a caller may have assigned since and which a refresh exists to
        discard. With no context that is the row's own tenant, so the read
        reaches that row and no other. Inside a tenant context it must be the
        active tenant: an object read through ``unscoped()`` from another
        tenant is refused (:class:`TenantReadRefused`) rather than reloaded
        from a tenant the context may not see.
        """
        loaded = self._hyper_loaded
        current = _resolve_value(self.tenant_id)
        row = current if loaded is None else loaded.get("tenant_id", current)
        tenant = get_tenant()
        if tenant is None:
            return row
        _require_write_kind(type(self), tenant)
        if row != tenant.tenant_id:
            raise TenantReadRefused(
                f"{type(self).__name__} row belongs to tenant {row!r} and is "
                f"not read from the context of tenant {tenant.tenant_id}"
            )
        return row


def _insert_owner(
    model: type[TenantMixin], explicit: int | None, operator: bool, verb: str
) -> int | None:
    """The tenant a row of ``model`` about to be created belongs to, or a refusal.

    The one insert rule (see :meth:`TenantMixin._scope_insert`). ``explicit``
    is the tenant the row names (None for none); ``operator`` is True for an
    explicit cross-tenant verb, which ``verb`` names in the refusal. Returns
    the tenant to store — None only for a no-context row of an application
    that opted out of ``TENANT_STRICT``.
    """
    tenant = get_tenant()
    if tenant is not None:
        _require_write_kind(model, tenant)
        if explicit is None:
            return tenant.tenant_id
        if explicit != tenant.tenant_id:
            raise TenantWriteRefused(
                f"{model.__name__} names tenant_id={explicit!r} inside the "
                f"context of tenant {tenant.tenant_id}; a row is created in the "
                f"active tenant or not at all"
            )
        return explicit
    if operator:
        if explicit is None:
            raise TenantWriteRefused(
                f"{model.__name__} created through {verb} with no tenant "
                f"context must name its tenant_id"
            )
        return explicit
    if get_setting("TENANT_STRICT"):
        raise TenantWriteRefused(
            f"{model.__name__} created with no active tenant context: create it "
            f"inside tenant_context(tenant_id) or through "
            f"{model.__name__}.objects.unscoped()"
        )
    return explicit


def _require_write_kind(model: type[TenantMixin], tenant: TenantRef) -> None:
    """Refuse a write under a context of the wrong kind for ``model``.

    The write-side twin of the queryset's scope check: an organization-scoped
    model written under a plain tenant context would store one table's id as
    another's.
    """
    expected = model._tenant_kind_value
    if expected is not None and tenant.kind != expected:
        raise TenantKindMismatch(TenantKind(expected), tenant.kind)


class HierarchicalTenantMixin(TenantMixin):
    """TenantMixin with parent reference for org→team→project hierarchies.

    Usage:
        class Team(HierarchicalTenantMixin, Model):
            class Meta:
                table = "teams"
            name: str = Field()
            # parent_tenant_id points to the parent org's tenant
    """

    class Meta:
        abstract = True

    parent_tenant_id: int | None = Field(default=None, index=True)


# ── Tenant Model (optional — for apps that want a tenant table) ───────────


class Tenant(StatusTimelineMixin, TimestampMixin, Model):
    """Optional tenant model for apps that need a tenant table.

    Supports hierarchical tenancy via parent_id (org → team → project), which
    is cleared rather than cascading so deleting a parent orphans its children
    instead of destroying their rows.

    This Model is the single source of truth for the ``hyper_tenants`` schema;
    ``ensure_tenant_table()`` derives the DDL from it.

    ``slug`` is a lower-case DNS label outside :data:`RESERVED_TENANT_SLUGS`.
    The validation engine strips and lower-cases it on construction and then
    matches :data:`TENANT_SLUG_PATTERN`; the table's CHECK holds the same
    pattern against every other writer. Because every stored slug is its own
    ``lower()``, the UNIQUE index on it refuses ``Acme`` beside ``acme``.

    ``parent_id`` is a declared hierarchy (``Meta.acyclic_parent``): the table
    refuses a row that names itself, or any write — ORM, bulk, raw SQL — that
    would make a tenant its own ancestor or pass the depth bound. A save is
    also checked before it is issued, with the reason named —
    see :func:`set_tenant_parent`.

    Whether a tenant is SUSPENDED is not a column. It is a status on the
    timeline (``TENANT_LIFECYCLE`` / ``TENANT_SUSPENDED``), with a start, an
    optional end, the actor and the reason — :func:`suspend_tenant` and
    :func:`reactivate_tenant` write it, :func:`tenant_table_status` reads it,
    and every resolver reads it through that one reader.
    """

    class Meta:
        table = "hyper_tenants"
        acyclic_parent = "parent_id"
        constraints = [
            Check("hyper_tenants_slug_grammar", Q(slug__regex=TENANT_SLUG_PATTERN)),
        ]

    class TimelineConfig:
        entity_type = TENANT_ENTITY_TYPE
        categories = {TENANT_LIFECYCLE: [TENANT_SUSPENDED]}

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    slug: str = Field(
        unique=True,
        strip_whitespace=True,
        to_lower=True,
        min_length=1,
        max_length=TENANT_SLUG_MAX_LENGTH,
        pattern=TENANT_SLUG_PATTERN,
    )
    parent_id: int | None = Field(
        default=None, foreign_key="hyper_tenants", on_delete="SET NULL", index=True
    )
    # db_default keeps the column writable by raw SQL that omits it; the
    # Python-side default_factory alone emits no DEFAULT clause.
    settings: dict[str, object] = Field(default_factory=dict, db_default={})


#: The largest id the tenant table's key holds, and its decimal digits — the
#: longest claim worth parsing. A larger claim names no tenant.
_TENANT_ID_MAX = row_id_ceiling(Tenant)
_MAX_ID_DIGITS = len(str(_TENANT_ID_MAX))


async def ensure_tenant_table(db=None) -> None:
    """Create ``hyper_tenants`` and the status timeline it reads suspension from.

    Safe to call repeatedly; the Models are the single source of truth. A
    table an older release created is brought to its model by the schema
    repairer before its indexes are asked for, as the RBAC and organization
    tables are (:func:`~hyperdjango.migrations.provision_tables`): CREATE
    TABLE IF NOT EXISTS leaves an existing table in the shape it was created
    with, a missing column or a wrong DEFAULT included.
    """
    await provision_tables(db if db is not None else get_db(), [Tenant, StatusEvent])


# ── Tenant hierarchy ──────────────────────────────────────────────────────

#: Walks a tenant's ancestors, bounded twice over. ``CYCLE`` stops the
#: recursion at the first id already on the path and marks that row, so a
#: chain the writers failed to keep acyclic ENDS rather than repeating until the
#: statement timeout; the depth predicate stops a merely very long chain.
#: Each bound is reported, never silently applied — see ``_ancestor_chain``.
_ANCESTORS_SQL: str = immortal(
    "WITH RECURSIVE ancestors(id, parent_id, depth) AS ("
    " SELECT id, parent_id, 0 FROM hyper_tenants WHERE id = $1"
    " UNION ALL"
    " SELECT t.id, t.parent_id, a.depth + 1"
    " FROM hyper_tenants t JOIN ancestors a ON t.id = a.parent_id"
    " WHERE a.depth < $2"
    ") CYCLE id SET is_cycle USING path "
    "SELECT id, parent_id, depth, is_cycle FROM ancestors ORDER BY depth"
)


async def _ancestor_chain(db, tenant_id: int) -> list[int]:
    """``[tenant_id, parent, grandparent, ...]``, or a refusal naming the defect."""
    rows = await db.query(_ANCESTORS_SQL, tenant_id, TENANT_HIERARCHY_MAX_DEPTH)
    chain: list[int] = []
    for row in rows:
        if row["is_cycle"]:
            raise TenantHierarchyError(
                f"The parent chain of tenant {tenant_id} is a cycle: tenant "
                f"{row['id']} is its own ancestor."
            )
        chain.append(row["id"])
    if rows and rows[-1]["parent_id"] is not None:
        # The walk stopped at the depth bound with a parent still to visit.
        raise TenantHierarchyError(
            f"The parent chain of tenant {tenant_id} is deeper than "
            f"{TENANT_HIERARCHY_MAX_DEPTH} levels."
        )
    return chain


async def get_tenant_hierarchy(db, tenant_id: int) -> list[int]:
    """Get the ancestor chain for a tenant using a recursive CTE.

    Returns ``[tenant_id, parent_id, grandparent_id, ...]`` ordered
    deterministically from leaf to root (a ``depth`` column carried through the
    recursion, 0 = the tenant itself), or ``[]`` when the tenant does not
    exist.

    Raises :class:`TenantHierarchyError` when the chain is a cycle or deeper
    than :data:`TENANT_HIERARCHY_MAX_DEPTH`. The query is bounded either way —
    ``CYCLE`` and the depth predicate end it at the first repeat or the bound —
    so a corrupt chain costs one short query and an error, not a connection
    held until the statement timeout, and never a truncated chain presented as
    the whole one.

    The recursive self-join, the ``CYCLE`` clause and the ``ORDER BY`` on a
    CTE-only column cannot be expressed through the ORM, so this is a single
    parameterised raw query.
    """
    return await _ancestor_chain(db, tenant_id)


async def set_tenant_parent(tenant_id: int, parent_id: int | None) -> Tenant:
    """Re-parent a tenant, in one transaction.

    The table is the guard (``Meta.acyclic_parent``): its trigger walks the
    new parent's chain under the hierarchy's advisory lock, held to COMMIT, and
    refuses a cycle (:class:`~hyperdjango.hierarchy.HierarchyCycleError`) or a
    chain past the depth bound (:class:`~hyperdjango.hierarchy.HierarchyDepthError`)
    -- so two of these racing to make A the parent of B and B the parent of A
    run one after the other, and the second is refused. A tenant as its own
    parent is refused by the table's CHECK.
    """
    db = get_db()
    async with db.transaction():
        tenant = await Tenant.objects.filter(id=tenant_id).first()
        if tenant is None:
            raise TenantHierarchyError(f"There is no tenant {tenant_id}.")
        tenant.parent_id = parent_id
        await tenant.save()
    return tenant


# ── Tenant status (existence + suspension) ────────────────────────────────


class TenantStatus(StrEnum):
    """What a claimed tenant id names, as far as serving it is concerned."""

    ACTIVE = "active"
    """The tenant exists and is not suspended: requests may be scoped to it."""

    SUSPENDED = "suspended"
    """The tenant exists and a suspension is in force."""

    MISSING = "missing"
    """No tenant has this id."""


for _status_member in TenantStatus:
    immortal(_status_member)

# Compared by identity per request, through a module global rather than a read
# off the enum class — see ``TenantMixin._tenant_kind_value`` for why a class
# attribute holding an enum member is the slow read on the free-threaded build.
_ACTIVE: TenantStatus = TenantStatus.ACTIVE
_SUSPENDED: TenantStatus = TenantStatus.SUSPENDED

#: Answers "does this tenant exist, and is it suspended" for one id space. The
#: default reads ``hyper_tenants`` and the status timeline; an application whose
#: tenants live in a table of its own supplies its own. It is awaited on a cache
#: miss only (see :func:`tenant_status`).
type TenantStatusSource = Callable[[int], Awaitable[TenantStatus]]

#: Answers "may the caller of this request act in this tenant" — synchronously,
#: from what the request already carries (the session materialized at login),
#: because it runs on every request that claims a tenant.
type TenantMembershipCheck = Callable[[Request, int], bool]


async def tenant_table_status(tenant_id: int) -> TenantStatus:
    """The status of a ``hyper_tenants`` row — the default status source.

    Existence from the tenant table, suspension from the status timeline: the
    one place suspension is recorded. Two indexed reads, run only when the
    calling thread has no fresh answer cached.
    """
    if not await Tenant.objects.filter(id=tenant_id).exists():
        return TenantStatus.MISSING
    if await get_timeline().is_active(TENANT_ENTITY_TYPE, tenant_id, TENANT_SUSPENDED):
        return TenantStatus.SUSPENDED
    return TenantStatus.ACTIVE


#: This thread's status answers: ``{source: {tenant_id: (status, expires_at)}}``.
#: Per thread, in a native slot, so the per-request read touches no container
#: another thread reads. Bounded by ``_STATUS_CACHE_MAX`` ids per source (a
#: ``BoundedMap``: past it the id answered first gives way) and by
#: ``TENANT_STATUS_TTL_SECONDS`` seconds per answer: a suspension reaches every thread
#: within the TTL, and at once on the thread that wrote it.
_STATUS_SLOT: int = thread_slot("tenancy.status_cache")
_STATUS_CACHE_MAX = 4096


async def tenant_status(source: TenantStatusSource, tenant_id: int) -> TenantStatus:
    """``source``'s answer for ``tenant_id``, from this thread's cache when fresh."""
    cache = _tls_get(_STATUS_SLOT)
    if cache is None:
        cache = {}
        _tls_set(_STATUS_SLOT, cache)
    entries = cache.get(source)
    if entries is None:
        entries = BoundedMap(_STATUS_CACHE_MAX)
        cache[source] = entries
    now = monotonic()
    entry = entries.get(tenant_id)
    if entry is not None and entry[1] > now:
        return entry[0]
    state = await source(tenant_id)
    if not isinstance(state, TenantStatus):
        raise TypeError(
            f"A tenant status source must return a TenantStatus, got "
            f"{type(state).__name__} for tenant {tenant_id}."
        )
    ttl = get_setting("TENANT_STATUS_TTL_SECONDS")
    if ttl > 0:
        entries[tenant_id] = (state, now + ttl)
    return state


def forget_tenant_status(tenant_id: int) -> None:
    """Drop the calling thread's cached status answers for ``tenant_id``.

    The suspension verbs call it so the thread that suspends a tenant stops
    serving it at once; every other thread's answer expires within
    ``TENANT_STATUS_TTL_SECONDS``.
    """
    cache = _tls_get(_STATUS_SLOT)
    if cache is None:
        return
    for entries in cache.values():
        entries.pop(tenant_id, None)


async def suspend_tenant(
    tenant_id: int, *, actor_id: int | None = None, reason: str = ""
) -> StatusEvent:
    """Suspend a tenant: one timeline event, which every resolver then reads."""
    tenant = await Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        raise TenantResolutionError(f"There is no tenant {tenant_id}.")
    event = await tenant.set_status(
        TENANT_LIFECYCLE, TENANT_SUSPENDED, reason=reason, actor_id=actor_id
    )
    forget_tenant_status(tenant_id)
    return event


async def reactivate_tenant(
    tenant_id: int, *, actor_id: int | None = None, reason: str = ""
) -> bool:
    """End a tenant's suspension. Returns whether one was in force."""
    tenant = await Tenant.objects.filter(id=tenant_id).first()
    if tenant is None:
        raise TenantResolutionError(f"There is no tenant {tenant_id}.")
    ended = await tenant.clear_status(
        TENANT_LIFECYCLE, reason=reason, actor_id=actor_id
    )
    forget_tenant_status(tenant_id)
    return ended


def _tenant_table_rows() -> QuerySet:
    """Every ``hyper_tenants`` row (:data:`TenantRows`)."""
    return Tenant.objects


async def _tenant_table_held(ids: list[int]) -> set[int]:
    """The tenants of ``ids`` with a suspension in force — one statement."""
    rows = (
        await StatusEvent.objects.filter(
            entity_type=TENANT_ENTITY_TYPE,
            entity_id__in=ids,
            status=TENANT_SUSPENDED,
            ended_at__isnull=True,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=utc_now()))
        .values_list("entity_id", flat=True)
        .all()
    )
    return {int(entity_id) for entity_id in rows}


register_tenant_source(
    TenantKind.TENANT,
    TenantSource(rows=_tenant_table_rows, held=_tenant_table_held),
)


# ── Membership checks ─────────────────────────────────────────────────────

#: The session key listing every tenant the user may act in, written at login
#: (see :func:`tenant_session_fields`) and read by
#: :func:`session_tenant_membership`.
TENANT_SESSION_KEY = "tenant_ids"

#: The session key naming the user's own tenant, read by the user resolver.
OWN_TENANT_SESSION_KEY = "tenant_id"


def tenant_session_fields(
    tenant_ids: Iterable[int], *, own: int | None = None
) -> dict[str, int | list[int]]:
    """The session fields the built-in membership checks read.

    Splat into ``build_session_data(..., **tenant_session_fields(ids))`` at
    login. The list is materialized once there so the per-request check is a
    membership test on data the request already carries; a change to the
    user's tenants reaches the session the way every authorization change
    does, by re-materializing it.
    """
    ids = sorted({_session_tenant_id(value) for value in tenant_ids})
    fields: dict[str, int | list[int]] = {TENANT_SESSION_KEY: ids}
    if own is not None:
        fields[OWN_TENANT_SESSION_KEY] = _session_tenant_id(own)
    return fields


def _session_tenant_id(value: int) -> int:
    if type(value) is not int or value < 1 or value > _TENANT_ID_MAX:
        raise ValueError(f"A tenant id is a positive row id, got {value!r}.")
    return value


def session_tenant_membership(request: Request, tenant_id: int) -> bool:
    """The caller may act in ``tenant_id`` when their session lists it.

    A hydrated account row (a ``User`` model rather than a session) answers
    from its own ``tenant_id`` column when it has one. Anything the session
    holds under :data:`TENANT_SESSION_KEY` that is not a list of ids is no
    membership at all.
    """
    user = request.user
    if user is None or not user.is_authenticated:
        return False
    if isinstance(user, Model):
        return isinstance(user, TenantMixin) and user.tenant_id == tenant_id
    ids = user.get(TENANT_SESSION_KEY)
    return isinstance(ids, (list, tuple, frozenset)) and tenant_id in ids


def any_visitor(request: Request, tenant_id: int) -> bool:
    """Every caller may be scoped to the tenant — the tenant is the SITE.

    For a deployment where the tenant a request resolves to is the site being
    visited (a shop on its own subdomain) rather than an authority the caller
    holds. Choose it only when every row a tenant-scoped query returns may be
    shown to any visitor of that site, and every row a visitor may write
    belongs to it; routes that need more still guard themselves.
    """
    return True


def _own_tenant_id(user) -> int | None:
    """The tenant an authenticated user's identity names, or None."""
    if user is None or not user.is_authenticated:
        return None
    if isinstance(user, Model):
        if not isinstance(user, TenantMixin):
            return None
        value = user.tenant_id
    else:
        value = user.get(OWN_TENANT_SESSION_KEY)
    if value is None:
        return None
    if type(value) is not int or value < 1 or value > _TENANT_ID_MAX:
        raise TenantResolutionError("The caller's own tenant id is not a row id.")
    return value


def own_tenant_membership(request: Request, tenant_id: int) -> bool:
    """The caller may act in the tenant their own identity names — and only it."""
    return _own_tenant_id(request.user) == tenant_id


# ── Verification ──────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TenantVerifier:
    """How a resolver decides whether a claimed tenant may scope a request.

    ``membership`` answers whether the caller may act in the tenant;
    ``status`` whether the tenant exists and is not suspended; ``kind`` which
    id space the claims name. Declared once, at construction, and read by
    :func:`verified_tenant` for every claim.

    A verifier with no membership check is refused — unless it is constructed
    with ``trusted_proxy=True``, which is the deployment stating that a proxy
    it controls sets the tenant header (or path) after authenticating the
    caller, and that clients cannot reach the application except through it.
    The name is the whole contract: with it, the claim is believed; existence
    and suspension are still checked.
    """

    membership: TenantMembershipCheck | None = None
    status: TenantStatusSource = tenant_table_status
    kind: TenantKind = TenantKind.TENANT
    trusted_proxy: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.kind, TenantKind):
            raise TenantConfigurationError(
                f"TenantVerifier(kind=...) takes a TenantKind, got {self.kind!r}."
            )
        if self.membership is None and not self.trusted_proxy:
            raise TenantConfigurationError(
                "TenantVerifier needs a membership check: without one every "
                "tenant a client names is believed. Pass membership= (for "
                "example session_tenant_membership), or trusted_proxy=True when "
                "a proxy you control sets the claim after authenticating."
            )
        if self.membership is not None and self.trusted_proxy:
            raise TenantConfigurationError(
                "TenantVerifier takes a membership check OR trusted_proxy=True, "
                "not both: a trusted proxy's claim is not checked against one."
            )
        require_sync_callable(
            self.membership, owner="TenantVerifier", param="membership"
        )
        require_async_callable(self.status, owner="TenantVerifier", param="status")


_resolver_total = _tel_metrics.CounterVec(
    "hyperdjango_tenant_resolver_total",
    "Tenant claim verification outcomes by result. 'not_member' is a caller "
    "naming a tenant they may not act in — a sweep across ids shows here",
    label_names=("result",),
)
_R_ALLOWED = immortal(("allowed",))
_R_TRUSTED = immortal(("trusted_proxy",))
_R_NOT_MEMBER = immortal(("not_member",))
_R_MISSING = immortal(("missing",))
_R_SUSPENDED = immortal(("suspended",))
_R_MALFORMED = immortal(("malformed",))
_R_KIND = immortal(("kind_mismatch",))


async def verified_tenant(
    request: Request, claimed: TenantRef, verifier: TenantVerifier
) -> TenantRef:
    """``claimed``, once the caller may act in it and it may be served.

    The one gate every built-in resolver returns through. In order:

    1. the claim names the verifier's kind of tenant;
    2. the caller may act in it — ``verifier.membership``, from the request
       alone, so a caller naming a tenant they are not in is refused before
       anything touches the database; skipped only for a trusted proxy;
    3. the tenant exists and is not suspended — ``verifier.status``, from the
       calling thread's cache when fresh (:func:`tenant_status`).

    Every refusal is :class:`TenantResolutionError`, which ``TenantMiddleware``
    turns into one 403 with the unified error body — the same answer for a
    tenant that does not exist as for one the caller is not in, so the refusal
    is not an existence oracle. Nothing falls back to another tenant or to no
    tenant.
    """
    tenant_id = claimed.tenant_id
    if claimed.kind is not verifier.kind:
        _resolver_total.inc_tuple(_R_KIND)
        raise TenantResolutionError(
            f"A claim of kind {claimed.kind.value!r} reached a verifier for "
            f"{verifier.kind.value!r} tenants."
        )
    membership = verifier.membership
    if membership is None:
        result = _R_TRUSTED
    elif membership(request, tenant_id) is True:
        result = _R_ALLOWED
    else:
        _resolver_total.inc_tuple(_R_NOT_MEMBER)
        raise TenantResolutionError(f"The caller may not act in tenant {tenant_id}.")
    state = await tenant_status(verifier.status, tenant_id)
    if state is not _ACTIVE:
        if state is _SUSPENDED:
            _resolver_total.inc_tuple(_R_SUSPENDED)
            raise TenantResolutionError(f"Tenant {tenant_id} is suspended.")
        _resolver_total.inc_tuple(_R_MISSING)
        raise TenantResolutionError(f"There is no tenant {tenant_id}.")
    _resolver_total.inc_tuple(result)
    return claimed


def parse_tenant_claim(raw: str, *, source: str) -> int:
    """A client's tenant claim as a row id, or a refusal naming where it came from.

    ASCII digits only, canonical (no sign, no padding, no leading zero), and in
    the identity column's range. Everything else is refused rather than read
    as some number: ``int()`` alone accepts ``" +1"``, ``"1_0"`` and digits
    from other scripts, and a parse that produces a value from a malformed
    claim scopes the request to a tenant the client did not name.
    """
    if (
        not raw
        or len(raw) > _MAX_ID_DIGITS
        or not (raw.isascii() and raw.isdigit())
        or raw[0] == "0"
    ):
        _resolver_total.inc_tuple(_R_MALFORMED)
        raise TenantResolutionError(
            f"Unusable tenant claim in {source}: {raw[:64]!r} is not a tenant id."
        )
    tenant_id = int(raw)
    if tenant_id > _TENANT_ID_MAX:
        _resolver_total.inc_tuple(_R_MALFORMED)
        raise TenantResolutionError(
            f"Unusable tenant claim in {source}: past the largest tenant id."
        )
    return tenant_id


# ── Built-in resolvers ────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TenantResolver:
    """A resolver that returns every tenant through :func:`verified_tenant`.

    Hand one to ``TenantMiddleware(resolve_tenant=...)``; the middleware awaits
    its :meth:`resolve`. ``None`` from :meth:`resolve` means the request claims
    no tenant (public, unscoped — under ``TENANT_STRICT`` a tenant query then
    matches nothing); a claim that fails any check raises
    :class:`TenantResolutionError`.
    """

    verifier: TenantVerifier

    async def resolve(self, request: Request) -> TenantRef | None:
        raise NotImplementedError


@dataclass(frozen=True, slots=True)
class HeaderTenantResolver(TenantResolver):
    """The tenant the request names in a header (``X-Tenant-ID``)."""

    header: str = "x-tenant-id"

    def __post_init__(self) -> None:
        if not self.header or self.header != self.header.lower():
            raise TenantConfigurationError(
                f"The tenant header is named in lower case, got {self.header!r}."
            )

    async def resolve(self, request: Request) -> TenantRef | None:
        raw = request.headers.get(self.header, "")
        if not raw:
            return None
        verifier = self.verifier
        tenant_id = parse_tenant_claim(raw, source=self.header)
        return await verified_tenant(
            request, TenantRef(tenant_id, (), verifier.kind), verifier
        )


@dataclass(frozen=True, slots=True)
class UrlTenantResolver(TenantResolver):
    """The tenant the request names in its path, ``/t/{tenant_id}/...``."""

    prefix: str = "/t/"

    def __post_init__(self) -> None:
        if len(self.prefix) < 3 or self.prefix[0] != "/" or self.prefix[-1] != "/":
            raise TenantConfigurationError(
                f"The tenant path prefix starts and ends with '/', got {self.prefix!r}."
            )

    async def resolve(self, request: Request) -> TenantRef | None:
        path = request.path
        prefix = self.prefix
        if not path.startswith(prefix):
            return None
        segment = path[len(prefix) :].partition("/")[0]
        verifier = self.verifier
        tenant_id = parse_tenant_claim(segment, source="the URL")
        return await verified_tenant(
            request, TenantRef(tenant_id, (), verifier.kind), verifier
        )


@dataclass(frozen=True, slots=True)
class SubdomainTenantResolver(TenantResolver):
    """The tenant whose slug is the request's leftmost host label.

    ``lookup_tenant`` maps a slug to a tenant id (``None`` when there is none).
    The label is lower-cased first — hosts are case-insensitive and slugs are
    stored lower-case. A host with no subdomain, or whose subdomain is one of
    :data:`RESERVED_TENANT_SLUGS`, claims no tenant; an unknown slug is a
    claim that failed, refused like any other.
    """

    lookup_tenant: Callable[[str], Awaitable[int | None]] | None = None

    def __post_init__(self) -> None:
        if self.lookup_tenant is None:
            raise TenantConfigurationError(
                "SubdomainTenantResolver needs lookup_tenant=, the slug → id read."
            )
        require_async_callable(
            self.lookup_tenant, owner="SubdomainTenantResolver", param="lookup_tenant"
        )

    async def resolve(self, request: Request) -> TenantRef | None:
        host = request.headers.get("host", "")
        if not host:
            return None
        # bounded: the Host header is part of the request head, and the native
        # server refuses a head that does not fit its 8 KiB connection buffer
        labels = host.partition(":")[0].lower().split(".")
        if len(labels) < 3:
            return None
        slug = labels[0]
        if slug in RESERVED_TENANT_SLUGS:
            return None
        tenant_id = await self.lookup_tenant(slug)
        if tenant_id is None:
            _resolver_total.inc_tuple(_R_MISSING)
            raise TenantResolutionError(f"No tenant has the slug {slug[:64]!r}.")
        if type(tenant_id) is not int or tenant_id < 1 or tenant_id > _TENANT_ID_MAX:
            raise TenantResolutionError(
                f"lookup_tenant returned {tenant_id!r} for {slug[:64]!r}, not a row id."
            )
        verifier = self.verifier
        return await verified_tenant(
            request, TenantRef(tenant_id, (), verifier.kind, slug), verifier
        )


@dataclass(frozen=True, slots=True)
class UserTenantResolver(TenantResolver):
    """The tenant the authenticated caller's own identity names.

    A session's ``tenant_id`` field (:data:`OWN_TENANT_SESSION_KEY`), or the
    ``tenant_id`` column of a ``User`` model that is itself a ``TenantMixin``.
    Membership is the identity, so the check is that the claim IS the caller's
    own tenant; existence and suspension are checked like any claim — a
    suspended tenant's users are refused, not served.
    """

    async def resolve(self, request: Request) -> TenantRef | None:
        tenant_id = _own_tenant_id(request.user)
        if tenant_id is None:
            return None
        verifier = self.verifier
        return await verified_tenant(
            request, TenantRef(tenant_id, (), verifier.kind), verifier
        )


def make_header_resolver(
    verifier: TenantVerifier, *, header: str = "x-tenant-id"
) -> HeaderTenantResolver:
    """Resolve the tenant from a request header, verified by ``verifier``.

    Usage::

        verifier = TenantVerifier(membership=session_tenant_membership)
        app.use(TenantMiddleware(resolve_tenant=make_header_resolver(verifier)))

    Behind a proxy that authenticates the caller and sets the header itself::

        TenantVerifier(trusted_proxy=True)
    """
    return HeaderTenantResolver(verifier, header)


def make_url_resolver(
    verifier: TenantVerifier, *, prefix: str = "/t/"
) -> UrlTenantResolver:
    """Resolve the tenant from a ``{prefix}{tenant_id}/...`` path, verified."""
    return UrlTenantResolver(verifier, prefix)


def make_subdomain_resolver(
    lookup_tenant: Callable[[str], Awaitable[int | None]], verifier: TenantVerifier
) -> SubdomainTenantResolver:
    """Resolve the tenant from the host's subdomain, verified.

    ``lookup_tenant`` is an ``async`` slug → id read::

        async def lookup(slug: str) -> int | None:
            tenant = await Tenant.objects.filter(slug=slug).first()
            return None if tenant is None else tenant.id

    ``verifier.kind`` says what the ids this lookup returns name — the
    deployment's statement, not the request's. The subdomain itself goes into
    ``TenantRef.slug``, where a name belongs.
    """
    return SubdomainTenantResolver(verifier, lookup_tenant)


def make_user_resolver(
    *,
    status: TenantStatusSource = tenant_table_status,
    kind: TenantKind = TenantKind.TENANT,
) -> UserTenantResolver:
    """Resolve the tenant the authenticated caller's identity names, verified.

    ``status`` is where the tenant's existence and suspension are read — the
    ``hyper_tenants`` table by default; an application whose tenant ids name
    rows of its own supplies its own source.
    """
    return UserTenantResolver(
        TenantVerifier(membership=own_tenant_membership, status=status, kind=kind)
    )


# ── TenantMiddleware (pluggable tenant resolution) ────────────────────────


@dataclass
class TenantMiddleware(TenantEstablisher):
    """Middleware that sets the tenant context for each request.

    Usage:
        app.use(TenantMiddleware(resolve_tenant=make_user_resolver()))

    ``resolve_tenant`` is a :class:`TenantResolver` — the built-ins are
    :func:`make_user_resolver`, :func:`make_header_resolver`,
    :func:`make_url_resolver` and :func:`make_subdomain_resolver`, each
    returning its tenant through :func:`verified_tenant` — or a callable
    ``(request) -> TenantRef | None`` (sync or async), such as the
    organizations layer's resolver. A callable of your own takes on the
    verification the built-ins do: a tenant the client names is a claim.

    The context lives for the request, and the tenant contextvar is reset as
    the handler unwinds — but a STREAMED body (``Response.stream`` /
    ``Response.sse``) produces its chunks after that. ``Response.stream``
    therefore captures the tenant active when the response is created and
    re-enters it around every chunk, on both the native and the ASGI path, so a
    ``TenantMixin`` query inside an SSE generator is scoped exactly as one in
    the handler body. A generator started outside a request — a background
    task, a job — still has to enter ``tenant_context`` itself.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        after=frozenset({IdentityEstablisher}),
        reason=(
            "It declares the TenantEstablisher capability, and the resolvers it "
            "is given read the caller: the user resolver reads request.user, and "
            "every verified resolver checks the claim against the caller's "
            "session. Installed outside authentication it sees an anonymous "
            "request, so a resolver that would have scoped the request returns "
            "None or refuses — a user resolver silently widening the request to "
            "unscoped rather than an error."
        ),
    )

    resolve_tenant: Callable | TenantResolver  # (request) -> TenantRef | None

    def __post_init__(self):
        if isinstance(self.resolve_tenant, TenantResolver):
            self.resolve_tenant = self.resolve_tenant.resolve
        # Cache async check once at init, not on every request
        self._is_async_resolver = inspect.iscoroutinefunction(self.resolve_tenant)

    async def __call__(self, request, call_next):
        # FAIL CLOSED: a resolver failure must NEVER degrade to "no tenant
        # filter" (which would expose every tenant's rows). We only proceed
        # unscoped when the resolver *explicitly* returns None (public).
        try:
            if self._is_async_resolver:
                tenant_ref = await self.resolve_tenant(request)
            else:
                tenant_ref = self.resolve_tenant(request)
        except TenantResolutionError as exc:
            # Name the actor. Without it the line cannot be joined to a
            # session, which makes it useless for the question this event
            # exists to answer: who tried.
            # Every user type on a request answers .id — User, SessionUser
            # and AnonymousUser alike — so this needs no probing.
            user = request.user
            actor = None if user is None else user.id
            logger.warning(
                "Tenant resolution failed for {path} (user={actor}): {err} "
                "— denying request",
                path=request.path,
                actor=actor,
                err=str(exc),
            )
            log = get_security_log()
            if log is not None:
                try:
                    await log.log_from_request(
                        SecurityEvent.PERMISSION_DENIED,
                        request,
                        user_id=actor,
                        detail=f"tenant resolution denied: {exc}",
                    )
                # blind-except: recording a denial must never turn it into a
                # 500. The denial is the control; the row is the record of it.
                except Exception:
                    logger.exception("security log write failed for a tenant denial")
            raise HTTPException(403, "Tenant resolution failed") from exc

        # A resolver must return TenantRef (scoped) or None (explicitly
        # public). Anything else is a programming error / ambiguity — deny
        # rather than silently disabling tenant filtering.
        if tenant_ref is not None and not isinstance(tenant_ref, TenantRef):
            logger.error(
                "Tenant resolver returned {typ}, expected TenantRef|None "
                "— denying request to avoid unfiltered cross-tenant access",
                typ=type(tenant_ref).__name__,
            )
            raise HTTPException(403, "Tenant resolution failed")

        token = _current_tenant.set(tenant_ref)
        if tenant_ref is not None:
            # Tell the observability layer here, while the request span is open
            # and this context is live. It cannot read the contextvar itself:
            # this module imports the security log, which imports the metric
            # facade, so an import the other way would fail at import time —
            # and by the time an outer middleware could read it, the reset
            # below has already run.
            note_active_tenant(tenant_ref.tenant_id, tenant_ref.kind.value)
        try:
            return await call_next(request)
        finally:
            _current_tenant.reset(token)


# ── Admin Helper (inject tenant condition into raw SQL) ───────────────────

#: The column the raw-SQL helpers compare, quoted once.
_TENANT_COLUMN: str = immortal(qi("tenant_id"))


def _tenant_column(table_alias: str | None) -> str:
    if table_alias is None:
        return _TENANT_COLUMN
    return f"{qi(table_alias)}.{_TENANT_COLUMN}"


def inject_tenant_condition(
    model_class: type,
    conditions: list[str],
    params: list,
    table_alias: str | None = None,
) -> None:
    """Inject the tenant filter into raw SQL conditions/params lists.

    No-op if the model doesn't use TenantMixin. With a tenant active, appends
    ``tenant_id = $N``. With none, it follows ``TENANT_STRICT`` exactly as
    ``TenantQuerySet`` does: strict appends a never-matching ``1 = 0`` so the
    raw query returns nothing rather than every tenant's rows; only an
    application that opted out of strict tenancy gets the unfiltered query.

    ``table_alias`` qualifies the column — pass it whenever the statement joins
    another table that may also have a ``tenant_id``.

    Usage in admin:
        inject_tenant_condition(config.model_class, conditions, params)
    """
    if not issubclass(model_class, TenantMixin):
        return
    tenant = get_tenant()
    if tenant is None:
        if get_setting("TENANT_STRICT"):
            conditions.append("1 = 0")
        return
    params.append(tenant.tenant_id)
    conditions.append(f"{_tenant_column(table_alias)} = ${len(params)}")


def tenant_where_suffix(
    model_class: type, params: list, table_alias: str | None = None
) -> str:
    """Return ' AND tenant_id = $N' suffix for single-record WHERE clauses.

    Returns an empty string if the model doesn't use TenantMixin. With no
    tenant active it follows ``TENANT_STRICT`` like
    :func:`inject_tenant_condition`: strict returns ``' AND 1 = 0'``. Appends
    the tenant id to ``params`` as a side effect when one is active.

    Usage:
        sql = f"SELECT * FROM {table} WHERE {pk} = $1{tenant_where_suffix(model, params)}"
    """
    if not issubclass(model_class, TenantMixin):
        return ""
    tenant = get_tenant()
    if tenant is None:
        return " AND 1 = 0" if get_setting("TENANT_STRICT") else ""
    params.append(tenant.tenant_id)
    return f" AND {_tenant_column(table_alias)} = ${len(params)}"


# The QuerySet subclass every tenant-scoped `filter()` clones is built per
# request; pinning it takes its type machinery off it. The resolvers are
# type-tested by the middleware and reached per request, as is the status enum
# they compare. TenantRef and TenantKind are pinned where they are defined, in
# `tenantref`.
pin_class(TenantQuerySet)
pin_class(TenantResolver)
pin_class(HeaderTenantResolver)
pin_class(UrlTenantResolver)
pin_class(SubdomainTenantResolver)
pin_class(UserTenantResolver)
pin_class(TenantVerifier)
pin_class(TenantStatus)
