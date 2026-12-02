#!/usr/bin/env python3
"""Every module-level ContextVar the platform reads per request is pinned.

What was wrong
--------------
The platform's stated order for per-request state said a ``ContextVar`` "costs
what a shared container costs", and put it below a ``get_ident()``-keyed table.
That came from the primitives benchmark's ``contextvar_unset`` /
``contextvar_set`` rows, which measured a few million reads a second and a
speedup far under one.

Those rows were not measuring ``ContextVar.get``. A ``ContextVar`` keeps the
calling thread's answer cached on itself, so the lookup is thread-local already.
What the rows measured was the load of the module-level NAME holding the
variable — an ordinary object, whose reference count every thread shares. The
ContextVar was guilty of being a global, not of being a ContextVar.

Why it mattered
---------------
Every ambient request-scoped read in this platform has that shape: a function
with no argument and no object of its own — ``get_tenant()``, ``current()``,
``get_language()``, ``record_query``'s gate — loading one module-level name and
asking it for the request's value. With the name unpinned, those reads sat at
four to eleven per cent of the machine's own control across eight and twenty
four threads. Pinning the variable is one call at import and takes the
reference count off the read for the life of the process, because a
``ContextVar`` is process-lifetime by construction: it is built once at module
level and never rebuilt, and what it HOLDS stays per-request and ordinary.

The stated order was also steering new code away from the right primitive. A
``ContextVar`` is the only correct shape when two requests share a thread, and
the order was telling authors it was the expensive one.

What this proves
----------------
1. **Every module-level ContextVar in the platform is pinned, by name.** The
   modules are enumerated and their namespaces walked for ``ContextVar``
   instances, so a NEW unpinned one fails here naming its module and
   attribute — which is the durable half. A check that listed the variables
   would pass for every variable someone forgot to list.
2. **Pinning changes nothing a caller can observe.** Set and get isolation
   across twenty-four threads and across two asyncio tasks on one thread, for
   the tenant and span-context variables: each flow reads back exactly what it
   set, and a token restores exactly what it replaced.
3. **The enumeration is real.** An unpinned ContextVar built here is reported
   as not immortal, so the truth table under the gate distinguishes.

Reverting the fix fails this: drop the ``immortal(...)`` wrapper from any of
the pinned variables and the immortality check fails naming that module and
that attribute.

Usage:
    uv run hyper-test contextvar_pinned
    uv run python scripts/test_contextvar_pinned.py

Measured peak RSS: 192 MB (one interpreter, 24 threads, no fixtures).
"""

# hyper-test: unit

import asyncio
import contextvars
import importlib
import re
import threading
from pathlib import Path

from _treescan import shipped

from hyperdjango.immortal import is_immortal
from hyperdjango.telemetry import context as span_context
from hyperdjango.telemetry.context import SpanContext
from hyperdjango.tenancy import (
    TenantKind,
    _current_tenant,
    get_tenant,
    set_tenant,
)
from hyperdjango.testkit import check, finish, run_main

#: Every module that defines a module-level ContextVar the platform reads on a
#: request path. Enumerated rather than listed variable by variable: the point
#: of the walk is that an unpinned variable ADDED to one of these modules fails
#: here by name, which a hand-kept list of variables cannot do.
#:
#: A module joins this list the moment it grows a module-level ContextVar. The
#: source-of-truth for what that set is today is ``grep -rn "ContextVar("
#: hyperdjango/``; anything it finds at module level belongs here.
CONTEXTVAR_MODULES: tuple[str, ...] = (
    "hyperdjango.database",
    "hyperdjango.i18n",
    "hyperdjango.logging._core",
    "hyperdjango.orgs.admin",
    "hyperdjango.orgs.session",
    "hyperdjango.performance",
    "hyperdjango.profiling",
    "hyperdjango.standalone_middleware",
    "hyperdjango.telemetry.context",
    "hyperdjango.telemetry.tracing",
    "hyperdjango.tenantref",
)

#: How many threads the isolation checks run at. The serving default, so the
#: isolation being asserted is the one a served process depends on.
THREADS = 24


def _module_contextvars(module_name: str) -> list[tuple[str, contextvars.ContextVar]]:
    """Every ``ContextVar`` bound at module level in ``module_name``."""
    module = importlib.import_module(module_name)
    found: list[tuple[str, contextvars.ContextVar]] = []
    # dynamic-attr: enumerating module globals for ContextVar instances so an
    # unpinned addition fails by name
    for name, value in vars(module).items():
        if isinstance(value, contextvars.ContextVar):
            found.append((name, value))
    return sorted(found)


def check_every_module_level_contextvar_is_pinned() -> None:
    """The gate: a module-level ContextVar is immortal, or it is named here."""
    total = 0
    for module_name in CONTEXTVAR_MODULES:
        found = _module_contextvars(module_name)
        check(
            f"{module_name} defines at least one module-level ContextVar",
            len(found) > 0,
            f"none found — take {module_name} off CONTEXTVAR_MODULES if it no "
            f"longer keeps request-scoped state, rather than leaving a row "
            f"here that asserts nothing",
        )
        for name, var in found:
            total += 1
            check(
                f"{module_name}.{name} is pinned",
                is_immortal(var),
                f"{module_name}.{name} is an ordinary object, so every "
                f"ambient read that loads this module-level name pays a "
                f"reference count all serving threads contend for. Wrap its "
                f"construction in hyperdjango.immortal.immortal() — or, on a "
                f"bootstrap-spine module, hyperdjango.immortal_compat.immortal.",
            )
    check(
        "the walk found the platform's request-scoped variables",
        total >= 12,
        f"only {total} module-level ContextVars found across "
        f"{len(CONTEXTVAR_MODULES)} modules — the walk is not reaching them, "
        f"so every row above passed while asserting nothing",
    )


def check_an_unpinned_contextvar_is_distinguished() -> None:
    """The reader answers False for a variable nobody pinned.

    Without this, an ``is_immortal`` that answered True for everything would
    make every row above pass.
    """
    ordinary: contextvars.ContextVar[int] = contextvars.ContextVar(
        "test_contextvar_pinned_ordinary", default=0
    )
    check(
        "an unpinned ContextVar reads as not immortal",
        is_immortal(ordinary) is False,
        "is_immortal answered True for a variable nothing pinned, so the gate "
        "above distinguishes nothing",
    )


def check_tenant_isolation_across_threads() -> None:
    """Twenty-four threads each read back their own tenant, not a neighbour's.

    A pinned ContextVar is still a ContextVar: the pin is about the reference
    count on the NAME, and this is what says it left the semantics alone.
    """
    seen: dict[int, int | None] = {}
    seen_lock = threading.Lock()
    barrier = threading.Barrier(THREADS)

    def body(index: int) -> None:
        set_tenant(index + 1, kind=TenantKind.ORGANIZATION, slug=f"org-{index}")
        barrier.wait()
        ref = get_tenant()
        with seen_lock:
            seen[index] = None if ref is None else ref.tenant_id

    threads = [threading.Thread(target=body, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check(
        "every thread reported a tenant",
        len(seen) == THREADS,
        f"{len(seen)} of {THREADS} threads reported",
    )
    wrong = {i: v for i, v in seen.items() if v != i + 1}
    check(
        "each thread read back the tenant it set",
        not wrong,
        f"threads read another flow's tenant: {wrong}",
    )


def check_span_context_isolation_across_threads() -> None:
    """The same, for the span context every traced request is inside."""
    seen: dict[int, int | None] = {}
    seen_lock = threading.Lock()
    barrier = threading.Barrier(THREADS)

    def body(index: int) -> None:
        span_context.set(
            SpanContext(
                trace_id_high=index + 1,
                trace_id_low=index + 1,
                span_id=index + 1,
                parent_id=0,
                sampled=True,
            )
        )
        barrier.wait()
        ctx = span_context.current()
        with seen_lock:
            seen[index] = None if ctx is None else ctx.span_id

    threads = [threading.Thread(target=body, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    check(
        "every thread reported a span context",
        len(seen) == THREADS,
        f"{len(seen)} of {THREADS} threads reported",
    )
    wrong = {i: v for i, v in seen.items() if v != i + 1}
    check(
        "each thread read back the span context it set",
        not wrong,
        f"threads read another flow's span: {wrong}",
    )


async def _two_tasks_one_thread() -> tuple[list[int | None], list[int | None]]:
    """Two tasks interleaved on ONE thread, each setting and re-reading.

    This is the case a per-thread shape gets wrong and a ContextVar gets right,
    and it is the reason the variable must stay a ContextVar: each Task runs in
    its own copy of the context, so B's set is invisible to A even though the
    two are multiplexed on one thread. The awaits force the interleave rather
    than hoping for it.
    """
    tenants: list[int | None] = [None, None]
    spans: list[int | None] = [None, None]

    async def flow(index: int) -> None:
        set_tenant(100 + index, kind=TenantKind.ORGANIZATION, slug=f"task-{index}")
        span_context.set(
            SpanContext(
                trace_id_high=100 + index,
                trace_id_low=100 + index,
                span_id=100 + index,
                parent_id=0,
                sampled=True,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        ref = get_tenant()
        ctx = span_context.current()
        tenants[index] = None if ref is None else ref.tenant_id
        spans[index] = None if ctx is None else ctx.span_id

    await asyncio.gather(flow(0), flow(1))
    return tenants, spans


def check_isolation_across_tasks_on_one_thread() -> None:
    """Two requests sharing a thread do not see each other's values."""
    tenants, spans = asyncio.run(_two_tasks_one_thread())
    check(
        "two tasks on one thread each read back their own tenant",
        tenants == [100, 101],
        f"tasks read {tenants}, expected [100, 101] — one task's set reached "
        f"the other, which is exactly the bleed a ContextVar exists to prevent",
    )
    check(
        "two tasks on one thread each read back their own span context",
        spans == [100, 101],
        f"tasks read {spans}, expected [100, 101]",
    )


def check_tokens_still_restore() -> None:
    """A token restores the value it replaced, pinned variable or not."""
    outer = set_tenant(7, kind=TenantKind.ORGANIZATION, slug="outer")
    inner = set_tenant(8, kind=TenantKind.ORGANIZATION, slug="inner")
    inner_ref = get_tenant()
    check(
        "the inner set is what reads back",
        inner_ref is not None and inner_ref.tenant_id == 8,
        f"read {inner_ref}",
    )
    _current_tenant.reset(inner)
    restored = get_tenant()
    check(
        "resetting the inner token restores the outer tenant",
        restored is not None and restored.tenant_id == 7,
        f"read {restored} after reset, expected tenant 7",
    )
    _current_tenant.reset(outer)
    check(
        "resetting the outer token restores no tenant",
        get_tenant() is None,
        f"read {get_tenant()} after the outermost reset, expected None",
    )


#: Service application modules are not imported here — a service module builds
#: its HyperApp and asks for its secrets at import — so their rule is held at
#: the source: every ``ContextVar(`` construction under ``services/`` sits
#: inside an ``immortal(`` call. (The bundled services carry the per-request
#: caller on the platform service principal and declare none today; the scan
#: holds any that a service adds.)
SERVICES_DIR = "services"

_CONTEXTVAR_CALL = re.compile(r"contextvars\.ContextVar\(|(?<![\w.])ContextVar\(")


def check_service_contextvars_are_pinned_at_the_source() -> None:
    """A service's module-level ContextVar is wrapped in ``immortal(``.

    The wrap is on the same statement, so the check reads the statement: the
    line the constructor call is on and the one before it, which is where
    ``= immortal(`` sits when the call is broken across lines.
    """
    repo_root = Path(__file__).resolve().parent.parent
    for path in sorted(shipped((repo_root / SERVICES_DIR), "*.py")):
        rel = path.relative_to(repo_root).as_posix()
        lines = path.read_text().splitlines()
        for index, line in enumerate(lines):
            if _CONTEXTVAR_CALL.search(line) is None or line.lstrip().startswith("#"):
                continue
            window = "\n".join(lines[max(0, index - 1) : index + 1])
            check(
                f"{rel}:{index + 1} ContextVar is pinned at its construction",
                "immortal(" in window,
                f"got: {line.strip()!r}",
            )


def main() -> bool:
    check_every_module_level_contextvar_is_pinned()
    check_service_contextvars_are_pinned_at_the_source()
    check_an_unpinned_contextvar_is_distinguished()
    check_tenant_isolation_across_threads()
    check_span_context_isolation_across_threads()
    check_isolation_across_tasks_on_one_thread()
    check_tokens_still_restore()
    return finish()


if __name__ == "__main__":
    run_main(main)
