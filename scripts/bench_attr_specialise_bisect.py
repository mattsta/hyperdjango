#!/usr/bin/env python3
"""Why an attribute read off a shared object does not parallelise, name by name.

On free-threaded Python an attribute read that the interpreter never
specialises runs the generic ``PyObject_GetAttr`` path, and that path takes the
owner's per-object critical section. A read off an object every thread shares —
the one application, a pinned middleware instance, a configuration record —
therefore serialises the whole server, while the read one line above it, off the
same object, runs at full width because its instruction happened to specialise.

The rule that decides which:

    ``instance_has_key`` (CPython 3.14 ``Python/specialize.c:1124-1129``) asks
    the TYPE's shared-key table whether instances are likely to hold the name,
    and for a class whose instances use inline values it answers from that
    table ALONE — ``return index >= 0``, the instance's own dictionary is never
    consulted. A name that never entered the table is ``shadow == false`` with
    ``kind == ABSENT``, which takes the ``case ABSENT`` arm that sets a cooldown
    and returns without specialising, forever.

A name fails to enter the table for one reason: the table is full. It holds at
most ``SHARED_KEYS_MAX_SIZE`` entries, one of which each new instance consumes
(``_PyObject_InitInlineValues``, ``Objects/dictobject.c:6829-6841``), and it is
seeded at class creation from the class's ``__static_attributes__`` — the
compiler's SORTED tuple of every name the class body assigns to ``self`` —
until the first insert finds no room (``_PyDict_NewKeysForClass``,
``Objects/dictobject.c:6802-6816``). So for a class that assigns more names to
``self`` than the table can hold, the surviving set is decided by nothing but
the alphabet: the first N names in sorted order specialise on every instance
for the life of the process, and every name after them never does.

That is the whole of the anomaly this program was written for. ``HyperApp``
assigns thirty-seven names to ``self`` against a table of thirty; ``router``,
``secret_key``,
``site_config``, ``static_dir``, ``templates_dir``, ``title`` and ``views_dir``
sort past the cut, so each of those reads ran the generic path off the one
shared application — measured at three per cent of this machine's control
across twenty-four threads — while ``_middleware``, ``_cached_handler``,
``allowed_hosts``, ``database_url``, ``debug`` and ``max_body_size``, which sort
inside it, ran at ninety-five to one hundred.

Two corollaries hold on any class and are asserted as facts by
``scripts/test_attr_specialise_rules.py``: materialising an instance's
``__dict__`` (``vars()``, ``__dict__``, ``copy``) unspecialises every later read
of that instance, and an instance's thirtieth and later attributes never
specialise because the table ran out.

The fix a class has when it cannot shrink its name set is to put what the
request path reads behind ONE attribute that is a SLOT: a slot is a member
descriptor on the type, classified ``OBJECT_SLOT`` before the shared-key table
is ever consulted, so it specialises to ``LOAD_ATTR_SLOT`` no matter how many
names the class assigns. ``HyperApp._serve`` is that attribute and
``_ServeRecord`` is the record behind it; the arms below measure the read that
replaced.

Usage:
    uv run python scripts/bench_attr_specialise_bisect.py --diagnose
    uv run python scripts/bench_attr_specialise_bisect.py
    uv run python scripts/bench_attr_specialise_bisect.py --only serve_record_field

Measured peak RSS: 190 MB (one interpreter, one application per arm plus one
per thread for the owned arm, no database).
"""

import argparse
import dis
import io
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from hyperdjango.app import HyperApp  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.request import Request  # noqa: E402
from hyperdjango.response import Response  # noqa: E402

#: Long enough for the settings validator. A benchmark constant, not a secret.
BENCH_SECRET_KEY = "attr-specialise-bisect-key-not-a-secret-value"

#: How many times an instruction is executed before its adaptive form is read.
#: The specialising counter backs off in tens, so a few thousand is past every
#: warm-up threshold and cheap.
WARM_ITERATIONS = 3000

#: Enough names to run any class's shared-key table dry twice over.
PROBE_NAMES = 64

#: Every specialised form ``LOAD_ATTR`` can take. A form outside this set is a
#: read that stayed generic.
SPECIALISED_FORMS: frozenset[str] = frozenset(
    {
        "LOAD_ATTR_INSTANCE_VALUE",
        "LOAD_ATTR_WITH_HINT",
        "LOAD_ATTR_SLOT",
        "LOAD_ATTR_CLASS",
        "LOAD_ATTR_CLASS_WITH_METACLASS_CHECK",
        "LOAD_ATTR_PROPERTY",
        "LOAD_ATTR_GETATTRIBUTE_OVERRIDDEN",
        "LOAD_ATTR_METHOD_WITH_VALUES",
        "LOAD_ATTR_METHOD_NO_DICT",
        "LOAD_ATTR_METHOD_LAZY_DICT",
        "LOAD_ATTR_NONDESCRIPTOR_WITH_VALUES",
        "LOAD_ATTR_NONDESCRIPTOR_NO_DICT",
        "LOAD_ATTR_MODULE",
    }
)


@dataclass(frozen=True, slots=True)
class AttrRead:
    """One name read off one object, and the form its instruction settled on."""

    name: str
    opname: str

    @property
    def specialised(self) -> bool:
        return self.opname in SPECIALISED_FORMS


def _probe_source(names: tuple[str, ...]) -> str:
    """One reader function per name, each with its own ``LOAD_ATTR``."""
    return "\n".join(
        f"def read_{i}(o):\n    o.{name}\n" for i, name in enumerate(names)
    )


def read_forms(obj: object, names: tuple[str, ...]) -> tuple[AttrRead, ...]:
    """Warm one read per name against ``obj`` and report each settled form.

    Each name gets its own function so each gets its own instruction: adaptive
    specialisation is per instruction, and a shared reader would report only
    whichever name warmed it first.
    """
    namespace: dict[str, object] = {}
    exec(compile(_probe_source(names), "<attr-probe>", "exec"), namespace)  # noqa: S102
    out: list[AttrRead] = []
    for index, name in enumerate(names):
        reader = namespace[f"read_{index}"]
        for _ in range(WARM_ITERATIONS):
            reader(obj)
        listing = io.StringIO()
        dis.dis(reader, adaptive=True, file=listing)
        opname = next(
            line.split()[0]
            for line in listing.getvalue().splitlines()
            if "LOAD_ATTR" in line
        )
        out.append(AttrRead(name=name, opname=opname))
    return tuple(out)


def _specialised_count(instance: object, names: tuple[str, ...]) -> int:
    """How many of ``names`` read off ``instance`` settled on a specialised form.

    A count rather than a first-failing index: the seeding walks
    ``__static_attributes__`` in SORTED order, which is not the order a probe
    assigns its names in, so the surviving set is a subset, not a prefix.
    """
    return sum(1 for read in read_forms(instance, names) if read.specialised)


def measure_runtime_shared_key_capacity() -> int:
    """How many names an instance can ADD to an empty table, measured.

    A class whose body assigns nothing to ``self`` starts with an empty table;
    its names enter in assignment order until the table is full. This is
    ``SHARED_KEYS_MAX_SIZE`` less the one entry ``_PyObject_InitInlineValues``
    consumed for the first instance, and it is measured rather than hard-coded
    so the number tracks the interpreter the suite actually runs on.
    """

    class Probe:
        pass

    instance = Probe()
    names = tuple(f"a{i}" for i in range(PROBE_NAMES))
    for index, name in enumerate(names):
        # dynamic-attr: the probe's whole subject is names chosen at runtime
        setattr(instance, name, index)
    return _specialised_count(instance, names)


def measure_seeded_shared_key_capacity() -> int:
    """How many names the SEEDING at class creation admits, measured.

    ``_PyDict_NewKeysForClass`` fills the table from ``__static_attributes__``
    before any instance exists, so nothing has consumed an entry yet and the
    seeded table holds one more name than an instance can add to an empty one.
    This is the capacity that decides a real class, whose names are all assigned
    in its own body.
    """
    names = tuple(f"a{i}" for i in range(PROBE_NAMES))
    body = "\n".join(
        f"        self.{name} = {index}" for index, name in enumerate(names)
    )
    source = f"class Seeded:\n    def __init__(self):\n{body}\n"
    namespace: dict[str, object] = {}
    exec(compile(source, "<seeded-probe>", "exec"), namespace)  # noqa: S102
    seeded_class = namespace["Seeded"]
    return _specialised_count(seeded_class(), names)


def predicted_shared_keys(cls: type, capacity: int) -> tuple[str, ...]:
    """The names of ``cls`` the interpreter's table holds, by the seeding rule.

    ``_PyDict_NewKeysForClass`` walks ``__static_attributes__`` — already sorted
    by the compiler — and stops at the first name that does not fit.
    """
    return tuple(sorted(cls.__static_attributes__))[:capacity]


def build_app() -> HyperApp:
    """An application brought up the way a served one is."""
    app = HyperApp(title="attr-specialise-bisect", secret_key=BENCH_SECRET_KEY)

    async def handler(request: Request, **kwargs: object) -> Response:
        return Response.text("ok")

    for pattern in ("/", "/books", "/books/{id:int}"):
        app.get(pattern)(handler)
    coroutine = app.startup()
    try:
        coroutine.send(None)
    except StopIteration:
        pass
    else:  # pragma: no cover - the bench app has no suspending startup hook
        coroutine.close()
        raise RuntimeError("startup suspended: this bench drives it synchronously")
    return app


_APP = build_app()


@dataclass(frozen=True, slots=True)
class _NamedHolder:
    """A one-field slotted record, the shape the fix reads through."""

    value: object


_HOLDER = immortal(_NamedHolder(_APP.router))


# ── The arms ──────────────────────────────────────────────────────────────────


def make_app_attr_late(_index: int) -> Callable[[int], None]:
    """A name that sorts PAST the application's shared-key cut."""
    app = _APP

    def work(_i: int) -> None:
        app.title  # noqa: B018

    return work


def make_app_attr_early(_index: int) -> Callable[[int], None]:
    """A name that sorts INSIDE it, on the same pinned application."""
    app = _APP

    def work(_i: int) -> None:
        app.max_body_size  # noqa: B018

    return work


def make_app_attr_slot(_index: int) -> Callable[[int], None]:
    """The serve record, reached through the slot the fix put on the class."""
    app = _APP

    def work(_i: int) -> None:
        app._serve  # noqa: B018

    return work


def make_serve_record_field(_index: int) -> Callable[[int], None]:
    """One field off the serve record — the read the request path now makes."""
    serve = _APP._serve

    def work(_i: int) -> None:
        serve.router  # noqa: B018

    return work


def make_holder_field(_index: int) -> Callable[[int], None]:
    """The same value off a one-field slotted record, as the ceiling."""
    holder = _HOLDER

    def work(_i: int) -> None:
        holder.value  # noqa: B018

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("app_attr_late", make_app_attr_late),
    ("app_attr_early", make_app_attr_early),
    ("app_attr_slot", make_app_attr_slot),
    ("serve_record_field", make_serve_record_field),
    ("holder_field", make_holder_field),
)


# ── Diagnosis ─────────────────────────────────────────────────────────────────


def diagnose() -> int:
    """Print the rule's evidence: the cut, the prediction, and what happened."""
    runtime_capacity = measure_runtime_shared_key_capacity()
    capacity = measure_seeded_shared_key_capacity()
    print("=" * 78)
    print("Attribute specialisation — which names the shared-key table holds")
    print("=" * 78)
    print(f"measured capacity, names seeded at class creation: {capacity}")
    print(f"measured capacity, names added by an instance:     {runtime_capacity}")

    static_names = tuple(sorted(HyperApp.__static_attributes__))
    predicted = predicted_shared_keys(HyperApp, capacity)
    print(f"HyperApp assigns {len(static_names)} names to self")
    print(f"  predicted in the table (sorted, first {capacity}): {len(predicted)}")
    print(f"  predicted past the cut: {len(static_names) - len(predicted)}")

    live = tuple(name for name in static_names if name in vars(_APP))
    reads = read_forms(_APP, live)
    generic = tuple(read.name for read in reads if not read.specialised)
    print(f"  live on this application: {len(live)}")
    print(f"  read generically: {len(generic)}")
    print(f"    {sorted(generic)}")
    mispredicted = tuple(
        read.name
        for read in reads
        if read.specialised is not (read.name in predicted)
        and read.opname != "LOAD_ATTR_SLOT"
    )
    print(f"  names the rule mispredicts: {len(mispredicted)} {sorted(mispredicted)}")

    print()
    print("the same names, form by form:")
    for read in reads:
        marker = " " if read.specialised else "!"
        print(f"  {marker} {read.name:<28} {read.opname}")

    print()
    print("the serve record the request path reads instead:")
    for read in read_forms(_APP, ("_serve",)):
        marker = " " if read.specialised else "!"
        print(f"  {marker} app._serve                   {read.opname}")
    record = _APP._serve
    for read in read_forms(record, tuple(type(record).__slots__)):
        marker = " " if read.specialised else "!"
        print(f"  {marker} _serve.{read.name:<21} {read.opname}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="print which names specialise and why, instead of measuring",
    )
    args = parser.parse_args()
    if args.diagnose:
        return diagnose()

    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())
    only = frozenset(args.only)
    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("Attribute specialisation — what each shape of read costs at width")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )
    for name, make in SUBJECTS:
        if only and name not in only:
            continue
        result = measure_scaling(make, threads=threads, seconds=args.seconds)
        print(f"\n{name}")
        for point in result.points:
            speedup = result.speedup_at(point.threads)
            fraction = speedup / control[point.threads]
            print(
                f"  {point.threads:>3} threads  {point.ops_per_sec:>13,.0f} ops/s  "
                f"{1e9 / point.ops_per_sec * point.threads:>8,.0f} ns/op  "
                f"{speedup:>6.2f}x  {fraction:>6.0%} of control"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
