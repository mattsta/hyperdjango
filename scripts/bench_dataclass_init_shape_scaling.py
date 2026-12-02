"""Thread scaling of the two ways a dataclass can get its constructor.

``@dataclass`` compiles ``__init__`` with ``exec`` inside a wrapper function
and passes the values the generated code needs as that wrapper's arguments, so
every default factory and every ``init=False`` default arrives as a CLOSURE
CELL. A cell is created once with the class and shared by every thread for the
life of the process, and reading one does not parallelise — not because of
what it holds (a cell holding an immortal object is no better) but because of
the read itself.

That makes the decorator's convenience a per-request cost for any dataclass a
handler builds, and it is invisible: the class reads correctly, the
single-thread microbenchmark is fine, and only the thread sweep shows the
ceiling. ``Response`` hit it — see ``hyperdjango/response.py`` — and every
other per-request dataclass can.

This is the harness for that question. It measures four shapes in ONE process,
alternating, so the answer does not depend on two runs of a loaded host
agreeing with each other:

``generated_factory``   the decorator's constructor, one default factory and
                        three ``init=False`` defaults — five cells read per
                        construction, which is what Response had;
``generated_plain``     the decorator's constructor with plain defaults only,
                        so it has no cells at all — the control for "is this
                        about dataclasses or about the cells";
``written``             ``init=False`` with the same constructor written out,
                        which is the shape the platform now uses;
``shared_cell``         one ``LOAD_DEREF`` of a shared cell and nothing else,
                        priced on its own so the cost has a number.

Usage:
    uv run python scripts/bench_dataclass_init_shape_scaling.py
    uv run python scripts/bench_dataclass_init_shape_scaling.py --label next
    uv run python scripts/bench_dataclass_init_shape_scaling.py --compare base next

Writes ``logs/dataclass_init_shape_scaling_<label>.json``.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.immortal import object_setattr  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

#: The body every shape's constructor is handed. Built rather than written as a
#: literal so each thread can own its own copy — a shared argument puts its own
#: reference count in the loop and flattens every shape equally.
BODY = b"x"


@dataclass(slots=True)
class GeneratedFactory:
    """What ``Response`` was: one default factory plus three private defaults.

    Its generated ``__init__`` carries five free variables — the
    has-default-factory sentinel and one per default it applies.
    """

    body: bytes = b""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str | None = None
    _streaming: bool = field(default=False, init=False, repr=False)
    _stream_iter: object | None = field(default=None, init=False, repr=False)
    _cookies: list[str] = field(default_factory=list, init=False, repr=False)


@dataclass(slots=True)
class GeneratedPlain:
    """The same four public fields with plain defaults: no cells at all.

    The control that separates "the decorator is slow" from "the cells are" —
    this one is generated too.
    """

    body: bytes = b""
    status: int = 200
    headers: dict[str, str] | None = None
    content_type: str | None = None


@dataclass(slots=True, init=False)
class Written:
    """The same fields as :class:`GeneratedFactory`, constructor written out."""

    body: bytes = b""
    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    content_type: str | None = None
    _streaming: bool = field(default=False, init=False, repr=False)
    _stream_iter: object | None = field(default=None, init=False, repr=False)
    _cookies: list[str] = field(default_factory=list, init=False, repr=False)

    def __init__(
        self,
        body: bytes = b"",
        status: int = 200,
        headers: dict[str, str] | None = None,
        content_type: str | None = None,
    ) -> None:
        self.body = body
        self.status = status
        self.headers = {} if headers is None else headers
        self.content_type = content_type
        self._streaming = False
        self._stream_iter = None
        self._cookies = []


@dataclass(frozen=True, slots=True)
class GeneratedFrozen:
    """A frozen dataclass's generated constructor.

    Frozen means the generated code cannot assign: it calls
    ``__dataclass_builtins_object__.__setattr__(self, name, value)`` once per
    field, and that name is a closure cell — so a frozen class reads one shared
    cell PER FIELD rather than one per default. Six fields, six reads.
    """

    a: int
    b: str
    c: float
    d: bool
    e: str
    f: int


@dataclass(frozen=True, slots=True, init=False)
class WrittenFrozen:
    """The same frozen class with its constructor written out.

    It still cannot assign — frozen is enforced by ``__setattr__`` and the
    point is to keep it — so it writes through ``object.__setattr__`` too. The
    difference is where that name comes from: a module-level global holding a
    PINNED value rather than a cell. Same object, different read.
    """

    a: int
    b: str
    c: float
    d: bool
    e: str
    f: int

    def __init__(self, a: int, b: str, c: float, d: bool, e: str, f: int) -> None:
        object_setattr(self, "a", a)
        object_setattr(self, "b", b)
        object_setattr(self, "c", c)
        object_setattr(self, "d", d)
        object_setattr(self, "e", e)
        object_setattr(self, "f", f)


@dataclass(slots=True, unsafe_hash=True, init=False)
class WrittenUnfrozen:
    """The same six fields, NOT frozen, assigned normally.

    The ceiling for this shape, and the control for what keeping frozen costs
    once the cell is gone: one plain store per field, with ``unsafe_hash`` so
    the class is still hashable by value the way the frozen one is.
    """

    a: int
    b: str
    c: float
    d: bool
    e: str
    f: int

    def __init__(self, a: int, b: str, c: float, d: bool, e: str, f: int) -> None:
        self.a = a
        self.b = b
        self.c = c
        self.d = d
        self.e = e
        self.f = f


def _shared_cell_reader():
    """A closure whose free variable is one cell every thread will share."""
    value = ["shared"]

    def read(_i: int) -> None:
        value

    return read


_SHARED_CELL_READER = _shared_cell_reader()


def make_generated_factory(_index: int):
    cls = GeneratedFactory
    body = b"".join([BODY[:1], BODY[1:]])

    def work(_i: int) -> None:
        cls(body=body)

    return work


def make_generated_plain(_index: int):
    cls = GeneratedPlain
    body = b"".join([BODY[:1], BODY[1:]])

    def work(_i: int) -> None:
        cls(body=body)

    return work


def make_written(_index: int):
    cls = Written
    body = b"".join([BODY[:1], BODY[1:]])

    def work(_i: int) -> None:
        cls(body=body)

    return work


def make_generated_frozen(_index: int):
    cls = GeneratedFrozen
    text = "".join(["x", "y"])

    def work(_i: int) -> None:
        cls(1, text, 2.0, True, text, 3)

    return work


def make_written_frozen(_index: int):
    cls = WrittenFrozen
    text = "".join(["x", "y"])

    def work(_i: int) -> None:
        cls(1, text, 2.0, True, text, 3)

    return work


def make_written_unfrozen(_index: int):
    cls = WrittenUnfrozen
    text = "".join(["x", "y"])

    def work(_i: int) -> None:
        cls(1, text, 2.0, True, text, 3)

    return work


def make_shared_cell(_index: int):
    return _SHARED_CELL_READER


SHAPES = {
    "generated_factory": make_generated_factory,
    "generated_plain": make_generated_plain,
    "written": make_written,
    "generated_frozen": make_generated_frozen,
    "written_frozen": make_written_frozen,
    "written_unfrozen": make_written_unfrozen,
    "shared_cell": make_shared_cell,
}


@dataclass(frozen=True, slots=True)
class ShapeCurve:
    shape: str
    freevars: int
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[ShapeCurve, ...]


#: Free variables each shape's constructor reads per call — the number this
#: whole harness exists to attach a cost to.
FREEVARS: dict[str, int] = {
    "generated_factory": len(GeneratedFactory.__init__.__code__.co_freevars),
    "generated_plain": len(GeneratedPlain.__init__.__code__.co_freevars),
    "written": len(Written.__init__.__code__.co_freevars),
    "generated_frozen": len(GeneratedFrozen.__init__.__code__.co_freevars),
    "written_frozen": len(WrittenFrozen.__init__.__code__.co_freevars),
    "written_unfrozen": len(WrittenUnfrozen.__init__.__code__.co_freevars),
    "shared_cell": 1,
}


def _curve(name: str, result: ScalingResult) -> ShapeCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return ShapeCurve(
        shape=name,
        freevars=FREEVARS[name],
        ops_per_sec=ops,
        ns_per_op={n: (n / v) * 1e9 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(label: str, seconds: float) -> ScalingReport:
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(name, measure_scaling(maker, THREADS, seconds, label=name))
        for name, maker in SHAPES.items()
    )
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(f"dataclass __init__ shape scaling — {report.label}")
    print(
        "  control (no shared state): "
        + "  ".join(f"{n}:{report.control_speedup[n]:.2f}x" for n in report.threads)
    )
    for curve in report.curves:
        print(f"  {curve.shape} ({curve.freevars} free variable(s) per call):")
        for n in report.threads:
            share = (
                curve.speedup[n] / report.control_speedup[n] * 100.0
                if report.control_speedup[n]
                else 0.0
            )
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>12,.0f} ops/s"
                f"  {curve.speedup[n]:>5.2f}x  {share:>4.0f}% of control"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"dataclass_init_shape_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"dataclass __init__ shape scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['shape']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>12,.0f} → {ob:>12,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x"
                f" → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds)
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"dataclass_init_shape_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
