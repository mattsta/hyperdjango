"""What the serialize plan costs when it is an ordinary object, measured in one run.

``Serializer._serialize_one`` walks a list of ``(field_name, getter)`` tuples
baked at class creation. The list, the tuples and the getters are ONE set of
objects that every instance on every thread reads, so before they were pinned
each serialize call paid a contended reference count for the list and one more
for every field. The scaling ledger's row for it went backwards as threads were
added.

The fix is ``hyperdjango.serializers.pin_serializer_class``. This file is the
evidence for it, and the bisection tool for whatever is left: the same six-field
serialize is measured many ways in ONE process, one arm after another, so an
answer does not depend on the machine being equally busy an hour apart — which
on a shared build host it never is. Run it with ``--only`` once a suspect is
named; the arms are written so that any two of them differ in one thing.

What it found after the plan was pinned, and what the arms below are for: the
plan was never the ceiling. Two things are, both of them shared TYPE machinery
rather than anything the serializer owns. Six ``isinstance(row, dict)`` checks
per row that answer False cost more than everything else put together (0.17x of
control on their own, and 6.15x with the row class's ``__mro__`` pinned), and
reaching the plan through the serializer instance rather than a local costs
another seven-fold at width even when the plan itself is immortal.

``pinned``              the shipped shape: the plan the metaclass built and
                        pinned.
``unpinned``            the same plan rebuilt after class creation and left
                        ordinary — the pre-fix shape, object for object.
``list_pinned``         rebuilt, with only the plan LIST pinned. The difference
                        from ``unpinned`` is what the one list read per call is
                        worth.
``list_tuples_pinned``  rebuilt, with the list and its tuples pinned but the
                        getter functions left ordinary. The difference from
                        ``pinned`` is what the six getter reads are worth, and
                        on 3.14t function objects are deferred-refcounted, so
                        the expectation is that it is nothing.
``own_plan``            the loop's body over a plan the thread built for
                        itself — the ceiling for this shape, with nothing on
                        the path another thread can see.
``class_plan``          the same body reading the pinned plan off the class per
                        call. Against ``own_plan`` it prices the class
                        attribute read; against ``pinned`` it prices the method
                        call around the loop.
``*_dict_row``          the arms above over a dict row, where the isinstance
                        check answers on the exact-type path and stops hiding
                        everything else. ``instance_plan_dict_row`` reaches the
                        plan through the instance dict instead of the class and
                        ``class_plan_dict_row_pinned_mro`` through a class whose
                        MRO is pinned, so the fall-through can be priced from
                        both sides; ``local_plan_*_attr`` add one ordinary
                        attribute read to the local-plan arm, which is the
                        control that says an attribute read is not the problem.
``flat_encoder``        the compiled whole-object encoder a pure-passthrough
                        serializer actually runs: one branch and one dict
                        literal, no per-field Python call, so it separates what
                        the loop costs from what reaching its contents costs.
``*_plain_row``         the same arms over a row with a ``__dict__`` rather
                        than slots, and ``own_plan_dict_row`` over a plain
                        dict. A slotted instance reads every field through a
                        member descriptor that lives on the shared class, so
                        the row's own declaration can put six shared touches
                        into a call that appears to share nothing — which is a
                        property of the fixture, not of the serializer, and has
                        to be measured before anything else here is believed.
``attr_read_*``         six ``getattr`` reads on a row and nothing else, and
                        ``item_read_dict`` the same six through ``dict.get``.
                        The smallest statement of the two branches every getter
                        chooses between, with the plan, the loop and the result
                        dict all removed.

Every arm gives each thread its own serializer instance and its own row, so the
only thing the threads share is the plan and the classes behind them — which is
the point.

Usage:
    uv run python scripts/bench_serializer_plan_scaling.py --label before
    uv run python scripts/bench_serializer_plan_scaling.py --label after
    uv run python scripts/bench_serializer_plan_scaling.py --compare before after

Writes ``logs/serializer_plan_scaling_<label>.json`` and prints the table.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _scaling import ScalingResult, measure_control, measure_scaling  # noqa: E402

from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.serializers import (  # noqa: E402
    Serializer,
    SerializerField,
    build_serialize_plan,
)

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)

#: The six fields a row of this shape carries, as one tuple the arms that read
#: a row directly walk.
FIELD_NAMES: tuple[str, ...] = (
    "id",
    "title",
    "price",
    "in_stock",
    "author_name",
    "rating",
)


@dataclass(slots=True)
class Book:
    """A row-shaped object for the serializer to walk.

    Slotted, which is how the scaling workload's row is declared — and every
    attribute read on a slotted instance goes through a member descriptor that
    lives on the CLASS, so the row's shape is itself a shared touch. The
    ``*_plain_row`` and ``*_dict_row`` arms are here to price that.
    """

    id: int
    title: str
    price: float
    in_stock: bool
    author_name: str
    rating: float


class PlainBook:
    """The same row with a ``__dict__``, which is what a hydrated model row is.

    ``Model.from_record`` populates an instance dictionary, so a serialized row
    in a served process reads its fields out of per-instance storage with no
    descriptor on the class in the way.
    """

    def __init__(self, book: Book) -> None:
        self.id = book.id
        self.title = book.title
        self.price = book.price
        self.in_stock = book.in_stock
        self.author_name = book.author_name
        self.rating = book.rating


class BookFields(Serializer):
    """Six plain passthrough fields — the shape a REST detail response has."""

    id: int = SerializerField()
    title: str = SerializerField()
    price: float = SerializerField()
    in_stock: bool = SerializerField()
    author_name: str = SerializerField()
    rating: float = SerializerField()


class Pinned(BookFields):
    """Plan as the metaclass leaves it."""


class Unpinned(BookFields):
    """Plan rebuilt and left ordinary."""


class ListPinned(BookFields):
    """Plan rebuilt, list pinned, tuples and getters ordinary."""


class ListTuplesPinned(BookFields):
    """Plan rebuilt, list and tuples pinned, getters ordinary."""


def _rebuild(cls: type, pin_list: bool, pin_tuples: bool) -> None:
    """Replace ``cls``'s plan with a fresh one, pinned only as far as asked.

    ``build_serialize_plan`` makes a new list, new tuples and new closures every
    time it runs, so this produces the pre-pin objects exactly rather than an
    imitation of them.
    """
    plan = build_serialize_plan(cls)
    if pin_list:
        immortal(plan)
    if pin_tuples:
        for entry in plan:
            immortal(entry)
    cls._serialize_plan = plan


_rebuild(Unpinned, pin_list=False, pin_tuples=False)
_rebuild(ListPinned, pin_list=True, pin_tuples=False)
_rebuild(ListTuplesPinned, pin_list=True, pin_tuples=True)


def _book() -> Book:
    """A row whose strings are this thread's own, not the interned literals."""
    return Book(
        id=4271,
        title="".join(["The", " Dispossessed"]),
        price=14.99,
        in_stock=True,
        author_name="".join(["Le", " Guin"]),
        rating=4.7,
    )


def _make_arm(cls: type) -> Callable[[int], Callable[[int], None]]:
    def make_work(_index: int) -> Callable[[int], None]:
        book = _book()
        serialize = cls()._serialize_one

        def work(_i: int) -> None:
            serialize(book)

        return work

    return make_work


def make_own_plan(_index: int) -> Callable[[int], None]:
    """``_serialize_one``'s body, over a plan this thread built for itself.

    The ceiling for the shape: the loop, the getters and the result dict, with
    no object on the path that any other thread can see. Whatever separates
    this from ``pinned`` is what reaching the plan through the class costs.
    """
    book = _book()
    serializer = Pinned()
    plan = build_serialize_plan(Pinned)

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in plan:
            result[field_name] = getter(serializer, book)

    return work


def make_instance_plan_dict_row(_index: int) -> Callable[[int], None]:
    """The same loop again, with the plan reached through the INSTANCE dict.

    ``self._serialize_plan`` misses the instance's own storage and is found on
    the class; this arm puts the identical (pinned) list in the instance dict
    first, so the lookup hits. Against ``class_plan_dict_row`` it says whether
    what costs is the class lookup or the attribute protocol in general.
    """
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    serializer = Pinned()
    serializer._plan = Pinned._serialize_plan

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in serializer._plan:
            result[field_name] = getter(serializer, book)

    return work


class PinnedMro(BookFields):
    """Plan as the metaclass leaves it, and the class's own MRO pinned too."""


immortal(PinnedMro)
immortal(PinnedMro.__mro__)
for _entry in PinnedMro.__mro__:
    immortal(_entry)


def make_class_plan_dict_row_pinned_mro(_index: int) -> Callable[[int], None]:
    """``class_plan_dict_row`` with the SERIALIZER class's ``__mro__`` pinned.

    An attribute read that is not in the instance's own storage falls through
    to the class, and the fall-through is what does not scale. If pinning the
    serializer class's MRO recovers it, the pin belongs beside the plan's.
    """
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    serializer = PinnedMro()

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in serializer._serialize_plan:
            result[field_name] = getter(serializer, book)

    return work


def make_local_plan_serializer_attr(_index: int) -> Callable[[int], None]:
    """Local plan, plus one attribute read on the SERIALIZER per call."""
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    serializer = Pinned()
    plan = build_serialize_plan(Pinned)

    def work(_i: int) -> None:
        result = {}
        context = serializer.context
        for field_name, getter in plan:
            result[field_name] = getter(serializer, book)
        if context is None:
            raise AssertionError

    return work


def make_local_plan_row_attr(_index: int) -> Callable[[int], None]:
    """Local plan, plus one attribute read on the ROW object per call.

    The pair with ``local_plan_serializer_attr`` says whether an attribute read
    costs because it is an attribute read, or because of what it is read from.
    """
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    row = PlainBook(source)
    serializer = Pinned()
    plan = build_serialize_plan(Pinned)

    def work(_i: int) -> None:
        result = {}
        title = row.title
        for field_name, getter in plan:
            result[field_name] = getter(serializer, book)
        if title is None:
            raise AssertionError

    return work


def make_class_plan_dict_row(_index: int) -> Callable[[int], None]:
    """``own_plan_dict_row``, but the plan is read off the class per call.

    The dict row takes the isinstance fast path, so this arm has nothing left
    on it except the class attribute read — which is what separates it from
    ``own_plan_dict_row`` and, together with ``serialize_one_dict_row``, says
    whether reaching a pinned plan THROUGH the class is itself contended.
    """
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    serializer = Pinned()

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in serializer._serialize_plan:
            result[field_name] = getter(serializer, book)

    return work


def make_class_plan(_index: int) -> Callable[[int], None]:
    """The same body, reading the pinned plan off the class on every call."""
    book = _book()
    serializer = Pinned()

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in serializer._serialize_plan:
            result[field_name] = getter(serializer, book)

    return work


def make_own_plan_plain_row(_index: int) -> Callable[[int], None]:
    """``own_plan`` over a ``__dict__`` row instead of a slotted one."""
    book = PlainBook(_book())
    serializer = Pinned()
    plan = build_serialize_plan(Pinned)

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in plan:
            result[field_name] = getter(serializer, book)

    return work


def make_serialize_one_dict_row(_index: int) -> Callable[[int], None]:
    """``_serialize_one`` itself over a dict row.

    The registered workload's shape. Read against ``own_plan_dict_row``, which
    is the same loop with the plan bound as a local, it prices what
    ``_serialize_one`` adds around the loop: the method frame, the ``obj is
    None`` test and the class attribute read that reaches the plan.
    """
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    serialize = Pinned()._serialize_one

    def work(_i: int) -> None:
        serialize(book)

    return work


def make_own_plan_dict_row(_index: int) -> Callable[[int], None]:
    """``own_plan`` over a dict row, the shape ``db.query`` hands back."""
    source = _book()
    book = {
        "id": source.id,
        "title": source.title,
        "price": source.price,
        "in_stock": source.in_stock,
        "author_name": source.author_name,
        "rating": source.rating,
    }
    serializer = Pinned()
    plan = build_serialize_plan(Pinned)

    def work(_i: int) -> None:
        result = {}
        for field_name, getter in plan:
            result[field_name] = getter(serializer, book)

    return work


def make_attr_read_slots(_index: int) -> Callable[[int], None]:
    """Six ``getattr`` reads on a slotted instance, and nothing else.

    The smallest statement of what a getter does once the plan is out of the
    way. The row is this thread's own object, so anything that fails to scale
    here is the attribute protocol reaching the shared class.
    """
    book = _book()
    names = tuple(FIELD_NAMES)

    def work(_i: int) -> None:
        for name in names:
            getattr(book, name, None)

    return work


def make_attr_read_plain(_index: int) -> Callable[[int], None]:
    """The same six reads on a ``__dict__`` instance."""
    book = PlainBook(_book())
    names = tuple(FIELD_NAMES)

    def work(_i: int) -> None:
        for name in names:
            getattr(book, name, None)

    return work


def make_item_read_dict(_index: int) -> Callable[[int], None]:
    """The same six reads on a dict row — the other branch of every getter."""
    source = _book()
    book = {name: getattr(source, name) for name in FIELD_NAMES}
    names = tuple(FIELD_NAMES)

    def work(_i: int) -> None:
        for name in names:
            book.get(name)

    return work


def make_isinstance_false(_index: int) -> Callable[[int], None]:
    """Six ``isinstance(row, dict)`` checks that answer False.

    Every smart getter runs this check before it reads a field, because one
    serializer class serializes both dict rows and model instances. A False
    answer is not the exact-type fast path: it walks the row class's ``__mro__``
    — one shared tuple, per field, per row.
    """
    book = _book()

    def work(_i: int) -> None:
        for _ in range(6):
            isinstance(book, dict)

    return work


@dataclass(slots=True)
class PinnedMroBook:
    """The same row whose CLASS has had its ``__mro__`` pinned."""

    id: int
    title: str
    price: float
    in_stock: bool
    author_name: str
    rating: float


immortal(PinnedMroBook)
immortal(PinnedMroBook.__mro__)
for _base in PinnedMroBook.__mro__:
    immortal(_base)


def make_isinstance_false_pinned_mro(_index: int) -> Callable[[int], None]:
    """The False check again, with the row class's ``__mro__`` pinned.

    If the walk is what does not scale, this is the whole fix, and it belongs
    wherever the row's class is created rather than anywhere near a serializer.
    """
    book = PinnedMroBook(4271, "x", 14.99, True, "y", 4.7)

    def work(_i: int) -> None:
        for _ in range(6):
            isinstance(book, dict)

    return work


def make_isinstance_true(_index: int) -> Callable[[int], None]:
    """The same six checks on a dict row, where the exact-type path answers."""
    book = {"id": 1}

    def work(_i: int) -> None:
        for _ in range(6):
            isinstance(book, dict)

    return work


def make_flat_encoder(_index: int) -> Callable[[int], None]:
    """The compiled whole-object encoder: one branch, one dict literal.

    What a pure-passthrough serializer's ``data`` actually runs. It makes no
    per-field Python call at all, so it separates the loop's cost from the
    cost of reaching what the loop reads.
    """
    book = _book()
    encode = Pinned._flat_encoder

    def work(_i: int) -> None:
        encode(book)

    return work


def make_flat_encoder_plain_row(_index: int) -> Callable[[int], None]:
    """The compiled encoder over a ``__dict__`` row."""
    book = PlainBook(_book())
    encode = Pinned._flat_encoder

    def work(_i: int) -> None:
        encode(book)

    return work


_SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("pinned", _make_arm(Pinned)),
    ("unpinned", _make_arm(Unpinned)),
    ("list_pinned", _make_arm(ListPinned)),
    ("list_tuples_pinned", _make_arm(ListTuplesPinned)),
    ("serialize_one_dict_row", make_serialize_one_dict_row),
    ("own_plan", make_own_plan),
    ("own_plan_plain_row", make_own_plan_plain_row),
    ("own_plan_dict_row", make_own_plan_dict_row),
    ("class_plan", make_class_plan),
    ("class_plan_dict_row", make_class_plan_dict_row),
    ("class_plan_dict_row_pinned_mro", make_class_plan_dict_row_pinned_mro),
    ("instance_plan_dict_row", make_instance_plan_dict_row),
    ("local_plan_serializer_attr", make_local_plan_serializer_attr),
    ("local_plan_row_attr", make_local_plan_row_attr),
    ("flat_encoder", make_flat_encoder),
    ("flat_encoder_plain_row", make_flat_encoder_plain_row),
    ("attr_read_slots", make_attr_read_slots),
    ("attr_read_plain", make_attr_read_plain),
    ("item_read_dict", make_item_read_dict),
    ("isinstance_false", make_isinstance_false),
    ("isinstance_false_pinned_mro", make_isinstance_false_pinned_mro),
    ("isinstance_true", make_isinstance_true),
)


@dataclass(frozen=True, slots=True)
class SubjectCurve:
    subject: str
    ops_per_sec: dict[int, float]
    ns_per_op: dict[int, float]
    speedup: dict[int, float]


@dataclass(frozen=True, slots=True)
class ScalingReport:
    label: str
    threads: tuple[int, ...]
    seconds: float
    control_speedup: dict[int, float]
    curves: tuple[SubjectCurve, ...]


def _curve(name: str, result: ScalingResult) -> SubjectCurve:
    ops = {p.threads: p.ops_per_sec for p in result.points}
    return SubjectCurve(
        subject=name,
        ops_per_sec=ops,
        ns_per_op={n: (n / v) * 1e9 for n, v in ops.items()},
        speedup={n: result.speedup_at(n) for n in ops},
    )


def measure(
    label: str, seconds: float, repeats: int, only: tuple[str, ...] = ()
) -> ScalingReport:
    if only:
        known = {name for name, _ in _SUBJECTS}
        unknown = sorted(set(only) - known)
        if unknown:
            raise SystemExit(
                f"--only names {unknown}, which this file does not measure. "
                f"Known arms: {sorted(known)}"
            )
    control = measure_control(THREADS, seconds)
    curves = tuple(
        _curve(
            name, measure_scaling(make, THREADS, seconds, label=name, repeats=repeats)
        )
        for name, make in _SUBJECTS
        if not only or name in only
    )
    return ScalingReport(
        label=label,
        threads=THREADS,
        seconds=seconds,
        control_speedup={n: control.speedup_at(n) for n in THREADS},
        curves=curves,
    )


def _print(report: ScalingReport) -> None:
    print(f"serializer plan scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.subject}:")
        for n in report.threads:
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>14,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>8,.0f} ns/op  {curve.speedup[n]:.2f}x"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"serializer_plan_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"serializer plan scaling — {before} → {after}")
    for ca, cb in zip(a["curves"], b["curves"], strict=True):
        print(f"  {ca['subject']}:")
        for n in map(str, a["threads"]):
            oa, ob = ca["ops_per_sec"][n], cb["ops_per_sec"][n]
            delta = (ob - oa) / oa * 100.0
            worst = min(worst, delta)
            print(
                f"    {int(n):>2} threads  {oa:>14,.0f} → {ob:>14,.0f} ops/s"
                f"  {delta:+.1f}%   speedup {ca['speedup'][n]:.2f}x"
                f" → {cb['speedup'][n]:.2f}x"
            )
    print(f"  worst throughput delta: {worst:+.1f}%")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", default="next")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument(
        "--repeats",
        type=int,
        default=3,
        help="alternating passes per point, median taken",
    )
    parser.add_argument("--compare", nargs=2, metavar=("BEFORE", "AFTER"))
    parser.add_argument(
        "--only",
        nargs="*",
        default=[],
        metavar="ARM",
        help="measure only these arms, for a narrow bisection",
    )
    args = parser.parse_args()
    if args.compare:
        return compare(*args.compare)
    report = measure(args.label, args.seconds, args.repeats, tuple(args.only))
    _print(report)
    LOGS.mkdir(exist_ok=True)
    out = LOGS / f"serializer_plan_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
