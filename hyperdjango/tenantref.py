"""
The tenant a request acts inside — the reference, and the one variable holding it.

``TenantRef`` and the ``ContextVar`` that carries it are read by layers far
below the tenancy machinery: a streaming response re-enters its tenant around
every chunk, the task queue carries a tenant into a task, telemetry notes the
active tenant. Those layers cannot import ``hyperdjango.tenancy`` — it defines
the ``Tenant`` model and the tenant-scoped ORM, so it is built on them — and
this module is what they import instead. It depends on nothing but the pin
helpers.

``hyperdjango.tenancy`` re-exports every name here; that is still the import
application code uses.
"""

import contextvars
from contextlib import contextmanager
from dataclasses import dataclass

from hyperdjango.enums import Enum, StrEnum
from hyperdjango.immortal import immortal, object_setattr, pin_class
from hyperdjango.types import JSONObject, JSONValue

#: The keys of a reference written as a row (``TenantRef.as_row``).
ROW_KEYS: frozenset[str] = frozenset({"tenant_id", "hierarchy", "kind", "slug"})


class TenantKind(StrEnum):
    """What KIND of thing a tenant reference names.

    A closed set, because the kind decides which table the id belongs to. A
    plain tenant id names a row in the tenancy layer's own table; an
    organization id names a row in the organizations layer's. They are
    different id spaces, and reading one as the other serves another party's
    rows.

    This is deliberately not free text. The field it replaced held both a kind
    and — from the subdomain resolver — a slug, so a customer whose subdomain
    happened to be ``org`` produced a tenant that every organization reader
    accepted as an organization. A slug is a name and the kind is a type; they
    are separate fields now, and only one of them is closed.
    """

    TENANT = "tenant"
    """A tenant with no further classification — the default."""

    ORGANIZATION = "org"
    """An organization, as the organizations layer defines one."""

    TEAM = "team"
    PROJECT = "project"


# Every member is process-lifetime, and a resolver hands one to each TenantRef
# it builds: pinned, that per-request load takes no shared reference count.
for _kind_member in TenantKind:
    immortal(_kind_member)


class InheritTenant(Enum):
    """The default of an enqueue's ``tenant=``: take the enqueuer's tenant.

    A task or a job runs later, on a worker, where no request is active. What
    tenant it acts inside is therefore decided at enqueue: by default the one
    the enqueuing code is inside (``get_tenant()``, read once), so work
    enqueued by an organization-scoped request queries that organization's
    rows. ``tenant=None`` runs it unscoped on purpose; ``tenant=ref`` names
    one. A distinct marker, because ``None`` already means "no tenant".

    Here, beside :class:`TenantRef`, because the in-process task queue
    (``hyperdjango.tasks``) and the job engine (``hyperdjango.jobs``) both take
    it and neither is the other's.
    """

    INHERIT = "inherit"


# ── Tenant Context (request-scoped via contextvars) ───────────────────────


@dataclass(slots=True, frozen=True, init=False)
class TenantRef:
    """Immutable reference to the active tenant for the current request.

    Frozen dataclass — cannot be mutated after creation.
    Stored in a ContextVar — async-safe, zero overhead when not set.

    The constructor is written out because the generated one reaches
    ``object.__setattr__`` — which is how a frozen class assigns — through a
    closure cell, once per field, and a reference is resolved once per
    tenant-scoped request. A shared cell does not parallelise even when what it
    holds is immortal; a pinned module-level binding of the same function does.
    Frozen is KEPT: this is what the ORM's filter trusts, and the tenancy suite
    asserts that it refuses mutation.

    ``kind`` says WHAT the id names, and therefore which table it came from.
    Every reader of the active tenant — the ORM's filter, the organization
    readers, the rate limiter, the meter — reads this one field, so two of them
    can no longer answer the same request with ids from different tables.

    ``slug`` is the name the request used to reach this tenant, when it used
    one (a subdomain, a path segment). It is a label, carried separately
    precisely so nothing can mistake it for the kind.
    """

    tenant_id: int
    hierarchy: tuple[int, ...] = ()  # ancestor chain for hierarchical tenancy
    kind: TenantKind = TenantKind.TENANT
    slug: str = ""

    def __init__(
        self,
        tenant_id: int,
        hierarchy: tuple[int, ...] = (),
        kind: TenantKind = TenantKind.TENANT,
        slug: str = "",
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out.

        Same parameters, same order, same defaults, same ``__post_init__`` call
        at the end — which is where the kind is still coerced through the enum.
        """
        object_setattr(self, "tenant_id", tenant_id)
        object_setattr(self, "hierarchy", hierarchy)
        object_setattr(self, "kind", kind)
        object_setattr(self, "slug", slug)
        self.__post_init__()

    def __post_init__(self):
        # Coerce through the enum so an unrecognised kind raises here, at the
        # call site that invented it, rather than becoming a context nothing
        # matches and no reader can classify.
        if not isinstance(self.kind, TenantKind):
            # dynamic-attr: the only way to normalize a field of a FROZEN dataclass from __post_init__; the name is this class's own literal field, not reflection over an unknown object
            object.__setattr__(self, "kind", TenantKind(self.kind))

    @property
    def is_organization(self) -> bool:
        """True when this id names an organization."""
        return self.kind is TenantKind.ORGANIZATION

    def as_row(self) -> JSONObject:
        """This reference as a JSON object -- the tenant a queued row runs
        inside -- that :meth:`from_row` reads back as an equal reference:
        every field, the kind by its value."""
        return {
            "tenant_id": self.tenant_id,
            "hierarchy": list(self.hierarchy),
            "kind": self.kind.value,
            "slug": self.slug,
        }

    @classmethod
    def from_row(cls, row: JSONValue) -> TenantRef:
        """The reference :meth:`as_row` wrote, or ``ValueError`` naming what
        is wrong. Strict, because the answer decides which rows the work
        reads: a row with a key missing or extra, an id that is not an
        integer (a bool is not one), a hierarchy that is not a list of
        integers, or a kind no member has is refused, never guessed at."""
        if not isinstance(row, dict) or set(row) != ROW_KEYS:
            raise ValueError(
                f"a tenant row is an object with exactly the keys "
                f"{sorted(ROW_KEYS)}, got {row!r}"
            )
        tenant_id = row["tenant_id"]
        hierarchy = row["hierarchy"]
        kind = row["kind"]
        slug = row["slug"]
        if type(tenant_id) is not int:
            raise ValueError(
                f"a tenant row's tenant_id is an integer, got {tenant_id!r}"
            )
        if not isinstance(hierarchy, list) or any(
            type(h) is not int for h in hierarchy
        ):
            raise ValueError(
                f"a tenant row's hierarchy is a list of integers, got {hierarchy!r}"
            )
        if not isinstance(kind, str) or kind not in _KIND_VALUES:
            raise ValueError(
                f"a tenant row's kind is one of {sorted(_KIND_VALUES)}, got {kind!r}"
            )
        if not isinstance(slug, str):
            raise ValueError(f"a tenant row's slug is a string, got {slug!r}")
        return cls(tenant_id, tuple(hierarchy), TenantKind(kind), slug)

    def as_columns(self) -> TenantColumns:
        """This reference as the four typed columns a table stores it in --
        the tenant a queued row runs inside, as facts the database can
        filter on -- that :meth:`TenantColumns.ref` reads back as an equal
        reference."""
        return TenantColumns(self.kind, self.tenant_id, self.hierarchy, self.slug)

    def key(self) -> TenantKey:
        """WHICH tenant this is -- its kind and id, nothing else (see
        :class:`TenantKey`)."""
        return TenantKey(self.kind, self.tenant_id)


#: Every kind's stored value (``TenantRef.from_row``, ``TenantColumns.stored``).
_KIND_VALUES: frozenset[str] = frozenset(k.value for k in TenantKind)


@dataclass(slots=True, frozen=True, init=False)
class TenantKey:
    """The identity of a tenant: its kind AND its id, and nothing else.

    What a row scoped to one tenant stores (``tenant_kind`` + ``tenant_id``)
    and what a read of such rows matches on. An id alone names no tenant --
    organization 7 and plain tenant 7 are different parties -- and a whole
    :class:`TenantRef` is more than an identity: two references to the same
    tenant reached by different slugs are unequal, so neither is a key. Two
    keys are equal exactly when they name the same tenant, which is what a
    cache keyed by scope and a dict of roles per scope need.

    The RBAC tables scope every grant by one (``None`` is the global scope,
    stored as ``tenant_kind`` and ``tenant_id`` both NULL).
    """

    kind: TenantKind
    tenant_id: int

    def __init__(self, kind: TenantKind, tenant_id: int) -> None:
        """Written out for the reason :class:`TenantRef` gives: one is built
        for every scoped permission read. The kind is coerced through the
        enum, so a kind no member has raises here; the id must be an integer
        (a bool is not one)."""
        if type(tenant_id) is not int:
            raise TypeError(f"a tenant key's tenant_id is an int, got {tenant_id!r}")
        object_setattr(
            self, "kind", kind if isinstance(kind, TenantKind) else TenantKind(kind)
        )
        object_setattr(self, "tenant_id", tenant_id)

    @classmethod
    def of(cls, tenant: TenantRef | None) -> TenantKey | None:
        """The key of ``tenant``; None (the global scope) for None."""
        return None if tenant is None else TenantKey(tenant.kind, tenant.tenant_id)

    @classmethod
    def org(cls, org_id: int) -> TenantKey:
        """The key of organization ``org_id``."""
        return TenantKey(TenantKind.ORGANIZATION, org_id)

    @classmethod
    def plain(cls, tenant_id: int) -> TenantKey:
        """The key of plain tenant ``tenant_id`` (:attr:`TenantKind.TENANT`)."""
        return TenantKey(TenantKind.TENANT, tenant_id)

    @classmethod
    def stored(cls, kind: str | None, tenant_id: int | None) -> TenantKey | None:
        """The key a row's ``tenant_kind`` / ``tenant_id`` pair names, None
        when both are NULL, or ``ValueError`` naming a pair half set -- either
        guess would decide which tenant's grants a read counts."""
        if kind is None and tenant_id is None:
            return None
        if kind is None or tenant_id is None:
            raise ValueError(
                f"a tenant's kind and tenant_id are set together or not at all, "
                f"got kind={kind!r} tenant_id={tenant_id!r}"
            )
        if kind not in _KIND_VALUES:
            raise ValueError(
                f"a tenant's stored kind is one of {sorted(_KIND_VALUES)}, got {kind!r}"
            )
        return TenantKey(TenantKind(kind), tenant_id)

    def ref(self) -> TenantRef:
        """A reference to this tenant, to activate it (``tenant_context``)."""
        return TenantRef(self.tenant_id, (), self.kind)

    def __str__(self) -> str:
        return f"{self.kind.value}:{self.tenant_id}"


def tenant_key_params(key: TenantKey | None) -> tuple[str | None, int | None]:
    """The ``(tenant_kind, tenant_id)`` values to bind for ``key``: the kind as
    its stored value, both None for the global scope."""
    if key is None:
        return (None, None)
    return (key.kind.value, key.tenant_id)


@dataclass(slots=True, frozen=True, init=False)
class TenantColumns:
    """A tenant reference -- or the absence of one -- as typed columns.

    The shape a table gives the tenant a row belongs to when the database has
    to read it: four columns, ``kind`` (a :class:`TenantKind` value as TEXT,
    NULL when the row is unscoped), ``tenant_id`` (BIGINT, NULL exactly when
    ``kind`` is), ``hierarchy`` (BIGINT[], empty when there is none) and
    ``slug`` (TEXT, empty when there is none). A JSON document would hide the
    tenant from every index and every CHECK; these columns can carry both, and
    the table declares the CHECK that ``kind`` and ``tenant_id`` are NULL
    together.

    :data:`UNSCOPED_COLUMNS` is the row that runs in no tenant. :meth:`of` maps a
    reference (or None) to its columns, :meth:`TenantRef.as_columns` is the
    same for a reference, :meth:`stored` reads the four values back from a
    row strictly, and :meth:`ref` turns them into the reference they name --
    or refuses, by name, a pair half set or an unscoped row carrying a
    hierarchy or a slug, because either answer it could guess would decide
    which tenant's rows the work reads.
    """

    kind: TenantKind | None
    tenant_id: int | None
    hierarchy: tuple[int, ...] = ()
    slug: str = ""

    def __init__(
        self,
        kind: TenantKind | None,
        tenant_id: int | None,
        hierarchy: tuple[int, ...] = (),
        slug: str = "",
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out: one
        is built for every enqueue and every claimed job, and the generated
        one reads a closure cell per construction (see :class:`TenantRef`)."""
        object_setattr(self, "kind", kind)
        object_setattr(self, "tenant_id", tenant_id)
        object_setattr(self, "hierarchy", hierarchy)
        object_setattr(self, "slug", slug)

    @classmethod
    def of(cls, tenant: TenantRef | None) -> TenantColumns:
        """The columns of ``tenant``; :data:`UNSCOPED_COLUMNS` for None."""
        return UNSCOPED_COLUMNS if tenant is None else tenant.as_columns()

    @classmethod
    def stored(
        cls,
        kind: str | None,
        tenant_id: int | None,
        hierarchy: list[int] | tuple[int, ...],
        slug: str,
    ) -> TenantColumns:
        """The columns as a row returned them, or ``ValueError`` naming what
        is wrong: a kind no member has, an id that is not an integer (a bool
        is not one), a hierarchy that is not a sequence of integers, a slug
        that is not a string. The pair rule is :meth:`ref`'s."""
        if kind is not None and (not isinstance(kind, str) or kind not in _KIND_VALUES):
            raise ValueError(
                f"a tenant's stored kind is one of {sorted(_KIND_VALUES)} or "
                f"NULL, got {kind!r}"
            )
        if tenant_id is not None and type(tenant_id) is not int:
            raise ValueError(
                f"a tenant's stored tenant_id is an integer or NULL, got {tenant_id!r}"
            )
        if not isinstance(hierarchy, (list, tuple)) or any(
            type(h) is not int for h in hierarchy
        ):
            raise ValueError(
                f"a tenant's stored hierarchy is an array of integers, got "
                f"{hierarchy!r}"
            )
        if not isinstance(slug, str):
            raise ValueError(f"a tenant's stored slug is a string, got {slug!r}")
        return cls(
            None if kind is None else TenantKind(kind),
            tenant_id,
            tuple(hierarchy),
            slug,
        )

    def ref(self) -> TenantRef | None:
        """The reference these columns name, None for an unscoped row, or
        ``ValueError`` naming what is half set."""
        if self.kind is None and self.tenant_id is None:
            if self.hierarchy or self.slug:
                raise ValueError(
                    f"an unscoped tenant (kind and tenant_id NULL) carries no "
                    f"hierarchy or slug, got hierarchy={self.hierarchy!r} "
                    f"slug={self.slug!r}"
                )
            return None
        if self.kind is None or self.tenant_id is None:
            raise ValueError(
                f"a tenant's kind and tenant_id are set together or not at all, "
                f"got kind={self.kind!r} tenant_id={self.tenant_id!r}"
            )
        return TenantRef(self.tenant_id, self.hierarchy, self.kind, self.slug)

    def as_params(self) -> tuple[str | None, int | None, list[int], str]:
        """The four values to bind, in column order: kind as its stored
        value, the hierarchy as a list (an array parameter)."""
        return (
            None if self.kind is None else self.kind.value,
            self.tenant_id,
            list(self.hierarchy),
            self.slug,
        )


#: The columns of a row that runs in no tenant.
UNSCOPED_COLUMNS: TenantColumns = TenantColumns(None, None, (), "")


# The tenant this request acts inside. A ContextVar and nothing else: two
# requests multiplexed on one event-loop thread must not see each other's
# tenant, and any per-thread shape would give them one tenant between them.
#
# PINNED, because the variable is reached by NAME. `get_tenant()` takes no
# argument — a tenant-scoped QuerySet building its WHERE clause, the admin
# rendering a column, `current_org_ref()` deciding whether the scope is an
# organization — so every one of those calls loads this module-level name, and
# a name whose value is an ordinary object costs a reference count all
# twenty-four threads contend for. That load, not `ContextVar.get`, is what the
# primitives benchmark was measuring when it recorded a ContextVar read at a
# fraction of control; pinned, the same read scales with the machine.
_current_tenant: contextvars.ContextVar[TenantRef | None] = immortal(
    contextvars.ContextVar("hyper_current_tenant", default=None)
)


def set_tenant(
    tenant_id: int,
    hierarchy: tuple[int, ...] | list[int] | None = None,
    kind: TenantKind = TenantKind.TENANT,
    slug: str = "",
) -> contextvars.Token:
    """Set the current tenant for this async context. Returns a reset token."""
    ref = TenantRef(
        tenant_id=tenant_id,
        hierarchy=tuple(hierarchy) if hierarchy else (),
        kind=kind,
        slug=slug,
    )
    return _current_tenant.set(ref)


def get_tenant() -> TenantRef | None:
    """Get the current tenant, or None if no tenant context is active."""
    return _current_tenant.get()


def active_tenant_key() -> TenantKey | None:
    """The key (kind and id) of the current tenant, or None outside one."""
    tenant = _current_tenant.get()
    return None if tenant is None else TenantKey(tenant.kind, tenant.tenant_id)


def clear_tenant() -> None:
    """Clear the current tenant context."""
    _current_tenant.set(None)


def current_org_ref() -> TenantRef | None:
    """The organization scoping this request, or None.

    A tenant context of some other kind (a plain tenant, a team) is NOT an
    organization: it returns None rather than letting an id from another
    table be read as an organization id.
    """
    tenant = _current_tenant.get()
    if tenant is None or not tenant.is_organization:
        return None
    return tenant


@contextmanager
def tenant_context(
    tenant_id: int,
    hierarchy: tuple[int, ...] | list[int] | None = None,
    kind: TenantKind = TenantKind.TENANT,
    slug: str = "",
):
    """Context manager for scoped tenant activation.

    Useful in tests, background tasks, and management commands:
        with tenant_context(tenant_id=42):
            posts = await Post.objects.all()  # scoped to tenant 42

    ``kind`` says what the id names. It defaults to a plain tenant, so code
    that means an organization must say so — an organization context activated
    without it would be filtered correctly by the ORM and read as no
    organization at all by every organization reader.
    """
    token = set_tenant(tenant_id, hierarchy, kind, slug)
    try:
        yield get_tenant()
    finally:
        _current_tenant.reset(token)


def context_in_tenant(tenant: TenantRef | None) -> contextvars.Context:
    """A copy of the current context with ``tenant`` active (None: no
    tenant), for work that runs later in a flow of its own -- a queued job,
    a task -- inside the tenant it was enqueued under. The caller runs the
    work in it (``ctx.run``, ``asyncio.create_task(..., context=ctx)``);
    the caller's own context is untouched."""
    ctx = contextvars.copy_context()
    ctx.run(_current_tenant.set, tenant)
    return ctx


@contextmanager
def site_context():
    """Run the enclosed block with NO tenant active.

    For the one kind of question that must not be answered inside whatever
    tenant the caller happens to be in: whether a principal holds something
    SITE-WIDE. Permission resolution merges the active tenant's grants into the
    answer, so an operator permission asked about inside a request scoped to an
    organization would count grants made inside that organization. The previous
    context is restored on exit, including on an exception.
    """
    token = _current_tenant.set(None)
    try:
        yield
    finally:
        _current_tenant.reset(token)


# The tenant identity a middleware resolves once per request and every scoped
# query reads back out of the ContextVar: built per request, so pinning the
# class takes its type machinery off the request path. Every scoped read asks
# TenantRef.is_organization, which reads TenantKind.ORGANIZATION off the class;
# pinning the class pins its members.
pin_class(TenantRef)
pin_class(TenantKind)

# Built once per enqueue or claimed row on every worker thread; the unscoped
# value is shared by all of them.
pin_class(TenantColumns)
immortal(UNSCOPED_COLUMNS)

# Built for every scoped permission read on every worker thread.
pin_class(TenantKey)
