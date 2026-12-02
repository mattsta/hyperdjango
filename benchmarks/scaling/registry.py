"""What a scaling workload is, and the one registry they all land in.

A workload is the smallest slice of a real per-request path that can be driven
in-process, plus the two facts the runner cannot infer: how many operations one
call performs (so a batched workload reports operations rather than batches),
and whether it needs a database.

It also names the platform modules it COVERS, which is what makes this a
standing discipline rather than a pile of benchmarks. ``scripts/
test_scaling_registry.py`` holds a fixed list of per-request modules against
those declarations, so adding a new hot path to the platform and not measuring
how it scales fails a gate instead of being noticed two releases later.

Registration is :class:`hyperdjango.extensions.Registry`, so the platform's one
duplicate policy applies here too: the same workload under the same name is a
no-op (a re-imported module costs nothing), a different one raises, and
``replace=True`` is how a caller says it meant to take the name over.

Writing one — the whole contract is in ``make_work``::

    @register
    def _cookie_parse() -> ScalingWorkload:
        return ScalingWorkload(
            name="cookie_parse",
            area="http",
            make_work=make_cookie_parse,
            description="parse_cookies on a four-cookie header",
            covers=("hyperdjango/native/__init__.py",),
        )

``make_work(index)`` is called ONCE PER THREAD and returns that thread's
callable. Everything the returned closure touches must be that thread's own or
a module-level constant it binds as a local: a shared object reached per call
puts a contended reference count in the loop, and then the harness contends
more than the code under test. That mistake produced three wrong conclusions
before it was found, so it is the first thing to check when a curve is flat.
"""

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.extensions import Registry, require_sync_callable

#: ``make_work(thread_index)`` → that thread's ``work(thread_index)`` callable.
MakeWork = Callable[[int], Callable[[int], None]]

#: Repository root, for validating that a ``covers`` path names a real module.
_ROOT = Path(__file__).resolve().parent.parent.parent

#: Every area module the registry knows about. Imported by :func:`load_all`.
_AREA_MODULES: tuple[str, ...] = (
    "benchmarks.scaling.workloads.templating",
    "benchmarks.scaling.workloads.http",
    "benchmarks.scaling.workloads.serialization",
    "benchmarks.scaling.workloads.json_values",
    "benchmarks.scaling.workloads.orm",
    "benchmarks.scaling.workloads.identity",
    "benchmarks.scaling.workloads.config",
    "benchmarks.scaling.workloads.telemetry",
    "benchmarks.scaling.workloads.logging",
    "benchmarks.scaling.workloads.middleware",
    "benchmarks.scaling.workloads.tenancy",
    "benchmarks.scaling.workloads.caching",
    "benchmarks.scaling.workloads.realtime",
    "benchmarks.scaling.workloads.metering",
    "benchmarks.scaling.workloads.presentation",
    "benchmarks.scaling.workloads.pricing",
    "benchmarks.scaling.workloads.analytics",
    "benchmarks.scaling.workloads.routing",
    "benchmarks.scaling.workloads.gateway",
    "benchmarks.scaling.workloads.book",
    "benchmarks.scaling.workloads.pager",
    "benchmarks.scaling.workloads.jobs",
    # Reference rows for how generic definitions scale (the gate
    # tests/test_generic_definitions_scale.py holds the platform to them).
    "benchmarks.scaling.workloads.typing_shapes",
    # The two lifetime primitives themselves — the native thread slot and a
    # pinned module table. Neither is a per-request path; both are the shapes
    # the per-request paths are being rebuilt on, so their curves are the
    # ceiling those paths can reach. The remaining `_SUBJECTS` rows in
    # scripts/bench_per_thread_primitives_scaling.py and
    # scripts/bench_thread_owned_state_scaling.py still belong here too, as
    # each site they describe migrates.
    "benchmarks.scaling.workloads.thread_state",
    # Twins for what the interpreter changed about sharing (3.15: frozendict,
    # automatic deferred reference counting) — reference rows that decide
    # which free-threading rules still hold.
    "benchmarks.scaling.workloads.interpreter_shapes",
)


@dataclass(frozen=True, slots=True)
class ScalingWorkload:
    """One measurable per-request path.

    Args:
        name: Unique across the registry, and the key the ledger records a
            verdict under. Stable: renaming one orphans its ledger history.
        area: The subsystem it belongs to, matching the module it is declared
            in — ``--area`` selects by this.
        make_work: Called once per thread, returns that thread's callable. See
            this module's docstring for why per-thread and not shared.
        description: What the call actually does, in one line. It is what the
            ledger prints beside the verdict, so it has to be readable by
            someone who has not opened the workload.
        covers: Repository-relative paths of the platform modules this
            exercises. The gate reads these.
        ops_per_call: Operations one ``work()`` call performs. Above 1 for a
            workload that batches — an async path driving a loop, say — so the
            reported rate is operations per second rather than batches.
        needs_database: PostgreSQL required. The runner skips these unless it
            was given a database.
        setup: Run once on the main thread before the workload is measured, for
            preparation that cannot happen per thread — seeding rows, opening a
            pool. ``make_work`` runs on every thread, so it is the wrong place.
        teardown: Run once after, whether or not the measurement raised.
        reference: Empty for a platform path. For a row kept to document a
            decision rather than to measure something the platform runs — a
            stdlib floor, a rejected alternative, the old source a path moved
            off, or a fixture that shares an input production never shares —
            the one-sentence reason it is kept. A reference row is measured
            like any other, so the decision it documents is re-read on every
            sweep, but the ledger lists it apart from the deep-dive queue: a
            curve the platform does not run is not work anyone can pick up.
    """

    name: str
    area: str
    make_work: MakeWork
    description: str
    covers: tuple[str, ...]
    ops_per_call: int = 1
    needs_database: bool = False
    setup: Callable[[], None] | None = None
    teardown: Callable[[], None] | None = None
    reference: str = ""

    def __post_init__(self) -> None:
        for label, value in (("name", self.name), ("area", self.area)):
            if not value or value.strip() != value:
                raise ValueError(
                    f"ScalingWorkload.{label} must be a non-empty, unpadded "
                    f"identifier; got {value!r}"
                )
        if not self.description.strip():
            raise ValueError(
                f"ScalingWorkload({self.name!r}).description is empty. The "
                f"ledger prints it beside the verdict; a workload nobody can "
                f"read is a number nobody can act on."
            )
        if not self.covers:
            raise ValueError(
                f"ScalingWorkload({self.name!r}).covers is empty. A workload "
                f"names the platform modules it exercises so the registry gate "
                f"can tell which per-request paths are unmeasured."
            )
        for module in self.covers:
            if not (_ROOT / module).is_file():
                raise ValueError(
                    f"ScalingWorkload({self.name!r}).covers names "
                    f"{module!r}, which is not a file in this checkout."
                )
        if self.reference and not self.reference.strip():
            raise ValueError(
                f"ScalingWorkload({self.name!r}).reference is blank. A "
                f"reference row states the decision it documents; leave it "
                f"empty for a platform path."
            )
        if self.ops_per_call < 1:
            raise ValueError(
                f"ScalingWorkload({self.name!r}).ops_per_call must be at "
                f"least 1; got {self.ops_per_call}"
            )
        require_sync_callable(
            self.make_work, owner=f"ScalingWorkload({self.name})", param="make_work"
        )
        require_sync_callable(
            self.setup, owner=f"ScalingWorkload({self.name})", param="setup"
        )
        require_sync_callable(
            self.teardown, owner=f"ScalingWorkload({self.name})", param="teardown"
        )


_WORKLOADS: Registry[str, ScalingWorkload] = Registry(
    subject="scaling workload", call="benchmarks.scaling.register"
)


def register(
    factory: Callable[[], ScalingWorkload],
) -> Callable[[], ScalingWorkload]:
    """Decorator: call ``factory`` and bind the workload it returns.

    A factory rather than a literal so a workload can build its fixtures at
    import time without a module-level statement doing it as a side effect.

    Duplicate policy: :class:`hyperdjango.extensions.Registry` — re-registering
    the identical workload is a no-op, a different one under a bound name
    raises.
    """
    workload = factory()
    _WORKLOADS.register(workload.name, workload)
    return factory


def unregister(name: str) -> bool:
    """Drop a registration. Returns whether it was bound.

    For the gate, which registers a probe workload to prove the duplicate
    policy is live and then has to leave the registry as it found it.
    """
    return _WORKLOADS.unregister(name)


def load_all() -> None:
    """Import every area module, so their registrations have run.

    Idempotent: module import is cached, so calling this from the runner, the
    ledger and the gate in one process registers once.
    """
    for module in _AREA_MODULES:
        __import__(module)


def workloads(
    area: str = "", only: tuple[str, ...] = (), with_database: bool = False
) -> tuple[ScalingWorkload, ...]:
    """Every registered workload, filtered and ordered by area then name.

    Args:
        area: Restrict to one area. Empty means all.
        only: Restrict to these names. Empty means all. A name that is not
            registered raises rather than measuring nothing quietly.
        with_database: Include the workloads that need PostgreSQL. They are
            excluded by default because a missing database is otherwise a
            confusing failure a long way into a run.
    """
    load_all()
    known = _WORKLOADS.snapshot()
    missing = sorted(set(only) - set(known))
    if missing:
        raise ValueError(
            f"no scaling workload named {', '.join(missing)}. Registered: "
            f"{', '.join(sorted(known))}"
        )
    chosen = [
        workload
        for workload in known.values()
        if (not area or workload.area == area)
        and (not only or workload.name in only)
        and (with_database or not workload.needs_database)
    ]
    return tuple(sorted(chosen, key=lambda w: (w.area, w.name)))


def areas() -> tuple[str, ...]:
    """Every area with at least one registered workload, sorted."""
    load_all()
    return tuple(sorted({w.area for w in _WORKLOADS.snapshot().values()}))


def references() -> dict[str, str]:
    """Every reference row's name, mapped to the decision it documents.

    The registry is the one place a row is declared a reference, so the ledger
    asks here on every load and every fold rather than storing a second copy
    of the answer that could disagree with the declaration.
    """
    load_all()
    return {
        name: workload.reference
        for name, workload in _WORKLOADS.snapshot().items()
        if workload.reference
    }


def covered_modules() -> frozenset[str]:
    """Every platform module some registered workload declares it covers."""
    load_all()
    covered: set[str] = set()
    for workload in _WORKLOADS.snapshot().values():
        covered.update(workload.covers)
    return frozenset(covered)
