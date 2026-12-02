# hyper-test: unit
"""Every composed mixin class runs mixin hooks compiled for itself.

Run: uv run hyper-test mixin_hooks_per_class

What was wrong
--------------
The soft-delete, versioned and tenant querysets' per-query hooks
(``__init__``, ``_clone``, ``_build_where_tree``, ``_mixin_cache_key``,
``_collect_mixin_params``) and ``TimestampMixin.save`` reached what follows
them on the MRO through ``type(self)._<Mixin>_next_<hook>``: one slot bound
per composed class, read by ONE method body shared by every class the mixin
was composed into. That load reads a different class for every composition.
The interpreter specialises it against the class it last saw and deoptimises
on the next, so a thread that touches several mixin models in turn — which is
what a request does — keeps running the generic load, and on the free-threaded
build the generic load locks the class it reads. Four models round-robin
measured a quarter to a third of this machine's control at twenty-four threads
while one model measured the control; the one-model row could not see it.

What the fix is
---------------
Each composed class compiles its own copy of each registered mixin hook from
the mixin's fixed source text, over a small pinned namespace in which the
successor (the next mixin's copy for the same class, or the plain definition
that follows the last mixin) is a global. A chain of mixins runs compiled to
compiled; nothing in a copy reads the class, and each copy only ever sees its
own class. The mixins' own bodies stay for an override that reaches them
through ``super()`` and for a mixin class used on its own.

What this proves
----------------
* SHAPE: each of four tenant + soft-delete compositions (both listing orders),
  a versioned composition and a single-table child of a composition carries its
  own compiled copy of every hook; no copy names ``type`` or has a closure
  cell; its namespace is pinned; the tenant-first chain hands on to the class's
  own soft-delete copy and that to ``QuerySet``, the soft-delete-first chain the
  other way; an application override is left alone and the mixin classes keep
  their shared bodies.
* SHAPE: after the four compositions are warmed in turn in the main thread —
  every branch of every hook, the way one serving thread sees them — every
  ``LOAD_ATTR`` and ``LOAD_GLOBAL`` in each class's hooks has specialised. The
  same holds for four timestamped models' ``save``. On the tree before the fix
  the classes run the shared bodies, the ``type(self)`` read stays generic, and
  these checks fail by name.
* BEHAVIOUR: each class's hooks return what the mixins' own bodies return for
  the same queryset — WHERE tree text and binds, cache key, bind values — with
  a tenant active, without one, unscoped and with deleted rows included; a
  timestamped save stamps both columns and reaches the model's own save.

The SQL/params/cache-key snapshot recorded before the conversion lives in
``scripts/test_mixin_queryset_successors.py`` and stays green beside this.

Measured peak RSS: 70 MB. One interpreter, no database, no server.
"""

import contextlib
import dis
from types import FunctionType

from hyperdjango.immortal import is_immortal
from hyperdjango.mixins import (
    SoftDeleteMixin,
    SoftDeleteQuerySet,
    TimestampMixin,
    VersionedMixin,
    VersionedQuerySet,
)
from hyperdjango.models import Field, Model
from hyperdjango.mrobind import HOOK_NAMESPACE_MARKER, is_compiled_hook
from hyperdjango.query import QuerySet
from hyperdjango.tenancy import (
    TenantKind,
    TenantKindMismatch,
    TenantMixin,
    TenantQuerySet,
    clear_tenant,
    set_tenant,
)
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.where import WhereNode

#: Rounds of the round-robin walk before the disassembly is read. The
#: interpreter specialises after a handful of consistent executions; this is
#: well past that and still a fraction of a second.
WARM_UP: int = 300

#: The queryset hooks every composition compiles.
HOOKS: tuple[str, ...] = (
    "__init__",
    "_clone",
    "_build_where_tree",
    "_mixin_cache_key",
    "_collect_mixin_params",
    "_tenant_scope",
)

#: The mixin querysets whose bodies are shared, and must stay so.
OWNERS: tuple[type, ...] = (SoftDeleteQuerySet, VersionedQuerySet, TenantQuerySet)


# ── Four tenant + soft-delete models, both listing orders ─────────────────────


class HookRowA(TenantMixin, SoftDeleteMixin):
    class Meta:
        table = "mixin_hooks_rows_a"

    tenant_kind = TenantKind.TENANT
    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class HookRowB(TenantMixin, SoftDeleteMixin):
    class Meta:
        table = "mixin_hooks_rows_b"

    tenant_kind = TenantKind.TENANT
    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class HookRowC(SoftDeleteMixin, TenantMixin):
    class Meta:
        table = "mixin_hooks_rows_c"

    tenant_kind = TenantKind.TENANT
    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class HookRowD(SoftDeleteMixin, TenantMixin):
    class Meta:
        table = "mixin_hooks_rows_d"

    tenant_kind = TenantKind.TENANT
    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


FOUR: tuple[type, ...] = (HookRowA, HookRowB, HookRowC, HookRowD)


class HookVersioned(VersionedMixin, SoftDeleteMixin):
    class Meta:
        table = "mixin_hooks_versioned"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)


class HookSTIParent(TenantMixin, SoftDeleteMixin):
    class Meta:
        table = "mixin_hooks_sti"

    id: int = Field(primary_key=True)
    type: str = Field(default="parent", max_length=32)


class HookSTIChild(HookSTIParent):
    class Meta:
        sti = True
        sti_type = "child"


# ── An application override on a composed class ──────────────────────────────


class _OverridingQuerySet(TenantQuerySet, SoftDeleteQuerySet):
    """An application class that overrides one hook and reaches the mixins."""

    def _mixin_cache_key(self):
        return ("app",) + super()._mixin_cache_key()


# ── Four timestamped models over a stub base save ─────────────────────────────


TRACE: list[str] = []


class _StubSave(Model):
    class Meta:
        abstract = True

    async def save(self, db=None, *, update_fields=None, _using=None):
        TRACE.append(type(self).__name__)
        return self


class StampA(TimestampMixin, _StubSave):
    class Meta:
        table = "mixin_hooks_stamp_a"

    id: int = Field(primary_key=True)


class StampB(TimestampMixin, _StubSave):
    class Meta:
        table = "mixin_hooks_stamp_b"

    id: int = Field(primary_key=True)


class StampC(TimestampMixin, _StubSave):
    class Meta:
        table = "mixin_hooks_stamp_c"

    id: int = Field(primary_key=True)


class StampD(TimestampMixin, _StubSave):
    class Meta:
        table = "mixin_hooks_stamp_d"

    id: int = Field(primary_key=True)


STAMPED: tuple[type, ...] = (StampA, StampB, StampC, StampD)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _run(coro) -> object:
    """Drive a coroutine that completes on its first step to its value."""
    try:
        coro.send(None)
    except StopIteration as finished:
        return finished.value
    coro.close()
    raise RuntimeError("a stubbed save suspended")


def _manager_class(model: type) -> type:
    return type(model.objects)


def _own_hooks(qs_class: type) -> dict[str, FunctionType]:
    return {
        hook: qs_class.__dict__[hook] for hook in HOOKS if hook in qs_class.__dict__
    }


def _chain(fn: FunctionType) -> list[FunctionType]:
    """``fn`` and every compiled copy it hands on to."""
    out = [fn]
    while True:
        successor = out[-1].__globals__.get("_next")
        if not isinstance(successor, FunctionType) or not is_compiled_hook(successor):
            return out
        out.append(successor)


def _what_runs(qs_class: type, hook: str) -> list[FunctionType]:
    """The function a class runs for ``hook``, and the compiled chain after it.

    Whatever ``qs_class`` resolves the name to — its own copy, or on the tree
    before the fix the mixin's shared body — plus the compiled copies that copy
    hands on to, and the copy the tenant hooks call for their scope.
    """
    # dynamic-attr: the hook name is the loop variable of a walk over the hook
    # list; what the class resolves it to is the subject of this test.
    first = getattr(qs_class, hook)
    functions = _chain(first) if isinstance(first, FunctionType) else []
    for fn in list(functions):
        scope = fn.__globals__.get("_scope")
        if isinstance(scope, FunctionType) and scope not in functions:
            functions.append(scope)
    return functions


def _loads(fn: FunctionType) -> list[str]:
    return [
        f"{instruction.opname} {instruction.argrepr}"
        for instruction in dis.get_instructions(fn, adaptive=True)
        if instruction.opname.startswith(("LOAD_ATTR", "LOAD_GLOBAL"))
    ]


def _generic_loads(fn: FunctionType) -> list[str]:
    return [
        load
        for load in _loads(fn)
        if load.split(" ")[0] in {"LOAD_ATTR", "LOAD_GLOBAL"}
    ]


def _tree_text(root: WhereNode) -> tuple[str, list[object]]:
    sql, params, _next_index = root.compile()
    return sql, params


def _observe(qs) -> tuple[object, ...]:
    """What a query takes from the hooks: tree, aliased tree, key, binds."""
    params: list[object] = []
    qs._collect_mixin_params(params)
    return (
        _tree_text(qs._build_where_tree()),
        _tree_text(qs._build_where_tree("t0", {})),
        qs._mixin_cache_key(),
        tuple(params),
    )


def _observe_shared(qs) -> tuple[object, ...]:
    """The same, through the mixins' own shared bodies (the reference)."""
    cls = type(qs)
    mro = cls.__mro__

    def shared(hook: str):
        # The first definition on the MRO that is not a compiled copy: the
        # mixin's own body, reaching on through its slot.
        for klass in mro:
            fn = klass.__dict__.get(hook)
            if fn is not None and not is_compiled_hook(fn):
                return fn
        raise LookupError(hook)

    params: list[object] = []
    shared("_collect_mixin_params")(qs, params)
    tree = shared("_build_where_tree")
    return (
        _tree_text(tree(qs)),
        _tree_text(tree(qs, "t0", {})),
        shared("_mixin_cache_key")(qs),
        tuple(params),
    )


def _drive_every_branch(model: type) -> None:
    """Run every branch of every hook of ``model``'s queryset once."""
    base = model.objects.filter()
    variants = (base, base.with_deleted(), base.unscoped())
    set_tenant(7, kind=TenantKind.TENANT, slug="t7")
    for qs in variants:
        _observe(qs._clone())
    set_tenant(8, kind=TenantKind.ORGANIZATION, slug="o8")
    with contextlib.suppress(TenantKindMismatch):
        base._mixin_cache_key()
    clear_tenant()
    for qs in variants:
        _observe(qs)
    with override_setting("TENANT_STRICT", False):
        _observe(base)


# ── Tests ─────────────────────────────────────────────────────────────────────


def test_each_class_has_its_own_hooks() -> None:
    classes = [_manager_class(m) for m in (*FOUR, HookVersioned, HookSTIChild)]
    seen_codes: dict[str, set[int]] = {hook: set() for hook in HOOKS}
    for qs_class in classes:
        own = _own_hooks(qs_class)
        expected = HOOKS if issubclass(qs_class, TenantQuerySet) else HOOKS[:4]
        check(
            f"{qs_class.__name__}: carries its own copy of every hook",
            set(own) == set(expected),
            f"own: {sorted(own)}",
        )
        for hook, fn in own.items():
            code = fn.__code__
            check(
                f"{qs_class.__name__}.{hook}: a compiled copy, not a shared body",
                is_compiled_hook(fn),
            )
            check(
                f"{qs_class.__name__}.{hook}: reads nothing off the class",
                "type" not in code.co_names and not code.co_freevars,
                f"names {code.co_names} cells {code.co_freevars}",
            )
            check(
                f"{qs_class.__name__}.{hook}: its namespace is its own and pinned",
                fn.__globals__.get(HOOK_NAMESPACE_MARKER) is True
                and is_immortal(fn.__globals__),
            )
            seen_codes[hook].add(id(code))
    for hook, codes in seen_codes.items():
        users = sum(1 for c in classes if hook in _own_hooks(c))
        check(
            f"{hook}: one code object per class ({users} classes)",
            len(codes) == users,
            f"{len(codes)} distinct",
        )


def _own_chain(qs_class: type, hook: str) -> list[FunctionType]:
    """The compiled chain ``qs_class`` carries for ``hook``, or empty."""
    top = qs_class.__dict__.get(hook)
    if not isinstance(top, FunctionType) or not is_compiled_hook(top):
        return []
    return _chain(top)


def _names_of(chain: list[FunctionType]) -> list[str]:
    return [fn.__qualname__ for fn in chain]


def test_the_chains_follow_each_mro() -> None:
    tree = QuerySet.__dict__["_build_where_tree"]
    tenant_first = _manager_class(HookRowA)
    chain = _own_chain(tenant_first, "_build_where_tree")
    check(
        "tenant first: tenant copy → soft-delete copy → QuerySet's",
        len(chain) == 2
        and "_scope" in chain[0].__code__.co_names
        and "_NOT_DELETED_CLAUSE" in chain[1].__code__.co_names
        and chain[1].__globals__["_next"] is tree,
        f"{_names_of(chain)}",
    )
    check(
        "tenant first: the scope the hooks call is the class's own copy",
        bool(chain)
        and chain[0].__globals__["_scope"]
        is tenant_first.__dict__.get("_tenant_scope"),
    )
    chain = _own_chain(_manager_class(HookRowC), "_build_where_tree")
    check(
        "soft-delete first: soft-delete copy → tenant copy → QuerySet's",
        len(chain) == 2
        and "_NOT_DELETED_CLAUSE" in chain[0].__code__.co_names
        and "_scope" in chain[1].__code__.co_names
        and chain[1].__globals__["_next"] is tree,
        f"{_names_of(chain)}",
    )
    chain = _own_chain(_manager_class(HookSTIChild), "_build_where_tree")
    last = chain[-1].__globals__["_next"] if chain else None
    check(
        "single-table child: the mixin chain ends in the discriminator layer",
        len(chain) == 2
        and last is not None
        and last.__qualname__ == "STIQuerySet._build_where_tree",
        f"{_names_of(chain)}",
    )


def test_overrides_and_owners_keep_their_bodies() -> None:
    check(
        "an application override is not replaced",
        _OverridingQuerySet.__dict__["_mixin_cache_key"].__qualname__
        == "_OverridingQuerySet._mixin_cache_key",
    )
    check(
        "the hooks it does not override are compiled for it",
        bool(_own_chain(_OverridingQuerySet, "_build_where_tree")),
    )
    for owner in OWNERS:
        for hook in HOOKS:
            fn = owner.__dict__.get(hook)
            if fn is not None:
                check(
                    f"{owner.__name__}.{hook}: the shared body stays",
                    not is_compiled_hook(fn),
                )
    set_tenant(3, kind=TenantKind.TENANT, slug="t3")
    qs = _OverridingQuerySet(HookRowA).filter()
    check(
        "the override reaches the mixins through super()",
        qs._mixin_cache_key()[:3] == ("app", "t", "scoped"),
        f"{qs._mixin_cache_key()}",
    )
    clear_tenant()


def _judge(
    label: str, runs: dict[str, list[FunctionType]], skip: frozenset[int]
) -> None:
    """Each class's functions are its own, and every load in them specialised.

    ``runs`` maps a class name to the functions it runs for one hook. A code
    object reached from more than one class is exactly the shared body whose
    class load thrashes — the adaptive state a disassembly shows is only the
    last class's, so the sharing is judged directly as well as the loads.
    """
    users: dict[int, set[str]] = {}
    for name, functions in runs.items():
        for fn in functions:
            users.setdefault(id(fn.__code__), set()).add(name)
    for name, functions in runs.items():
        for fn in functions:
            if id(fn.__code__) in skip:
                continue
            shared = sorted(users[id(fn.__code__)] - {name})
            generic = _generic_loads(fn)
            check(
                f"{name}: {label} runs {fn.__qualname__} of its own, every load specialised",
                not shared and not generic and bool(_loads(fn)),
                f"shared with {shared}; still generic: {generic}",
            )


def test_every_load_in_every_hook_specialises() -> None:
    """Warm the four in turn in the main thread, then read what each runs."""
    for _ in range(WARM_UP):
        for model in FOUR:
            _drive_every_branch(model)
    for hook in HOOKS:
        base = QuerySet.__dict__.get(hook)
        skip = frozenset() if base is None else frozenset({id(base.__code__)})
        _judge(
            hook,
            {m.__name__: _what_runs(_manager_class(m), hook) for m in FOUR},
            skip,
        )


def test_every_load_in_every_save_specialises() -> None:
    rows = [model(id=i + 1) for i, model in enumerate(STAMPED)]
    for _ in range(WARM_UP):
        for row in rows:
            _run(row.save())
    for model in STAMPED:
        save = model.__dict__.get("save")
        check(
            f"{model.__name__}: carries its own compiled save",
            save is not None and is_compiled_hook(save),
        )
    # dynamic-attr: what each class resolves ``save`` to, its own copy or the
    # mixin's shared body, is the subject here.
    _judge("save", {m.__name__: [m.save] for m in STAMPED}, frozenset())


def test_hooks_answer_as_the_shared_bodies_do() -> None:
    for model in (*FOUR, HookVersioned, HookSTIChild):
        base = model.objects.filter()
        variants = [base, base.with_deleted()]
        if issubclass(type(base), TenantQuerySet):
            variants.append(base.unscoped())
        if issubclass(type(base), VersionedQuerySet):
            variants.append(base.with_versions())
        for label, activate in (
            ("tenant", lambda: set_tenant(5, kind=TenantKind.TENANT, slug="t5")),
            ("no tenant", clear_tenant),
        ):
            activate()
            for i, qs in enumerate(variants):
                check(
                    f"{model.__name__} [{label}, variant {i}]: same answers",
                    _observe(qs) == _observe_shared(qs),
                    f"{_observe(qs)} != {_observe_shared(qs)}",
                )
        clear_tenant()
    set_tenant(6, kind=TenantKind.ORGANIZATION, slug="o6")
    for model in FOUR:
        refused: TenantKindMismatch | None = None
        try:
            model.objects.filter()._mixin_cache_key()
        except TenantKindMismatch as error:
            refused = error
        check(
            f"{model.__name__}: a tenant of the other kind is refused, naming both",
            refused is not None
            and refused.expected is TenantKind.TENANT
            and refused.actual is TenantKind.ORGANIZATION,
            f"{refused!r}",
        )
    check(
        "a model that names no kind is scoped by whichever tenant is active",
        HookSTIChild.objects.filter()._mixin_cache_key()[:2] == ("t", "scoped")
        and 6 in HookSTIChild.objects.filter()._collect_where_params(),
    )
    set_tenant(5, kind=TenantKind.TENANT, slug="t5")
    qs = HookRowA.objects.filter().with_deleted()
    clone = qs._clone()
    check(
        "a clone carries both mixins' state",
        clone._include_deleted is True and clone._unscoped is False,
    )
    clear_tenant()


def test_save_stamps_and_reaches_the_base() -> None:
    TRACE.clear()
    row = StampB(id=9)
    returned = _run(row.save())
    check("the base save ran once", TRACE == ["StampB"], f"{TRACE}")
    check("the save returns what the base returned", returned is row)
    check(
        "both columns stamped with one clock read",
        row.created_at is not None and row.created_at == row.updated_at,
    )


def main() -> int:
    test_each_class_has_its_own_hooks()
    test_the_chains_follow_each_mro()
    test_overrides_and_owners_keep_their_bodies()
    test_hooks_answer_as_the_shared_bodies_do()
    test_save_stamps_and_reaches_the_base()
    test_every_load_in_every_hook_specialises()
    test_every_load_in_every_save_specialises()
    return finish()


if __name__ == "__main__":
    run_main(main)
