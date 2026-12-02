#!/usr/bin/env python3
# hyper-test: unit
"""``Logger.bind()`` builds its logger without a closure cell or a shared copy.

What was wrong. ``Logger`` was a plain ``@dataclass`` with three
``default_factory`` fields, so its generated ``__init__`` read each factory
through a closure cell of the function that compiled it — one cell per class,
shared by every thread that builds a logger — and ``bind()`` built one per
call. A request handler that binds its request id does that per request.
``bind()`` also unpacked the parent's extra (``{**self._extra, **kwargs}``,
which takes the dict's lock even when it is empty and the parent is the one
module logger every thread shares) and copied the patcher list; ``opt()`` and
``patch()`` copied both again. ``_logger`` was not on the hot-module gate, so
nothing held the class to the written-constructor rule.

What the fix is. ``Logger`` and ``Catcher`` write their constructors
(``init=False``); both classes are pinned. The bound extra and the patchers
are never mutated after construction, so a derived logger shares them — the
patchers are a tuple — and ``bind()`` adopts the call's own keyword dict when
the parent has no extra, copying only a non-empty one.
``hyperdjango.logging._logger`` is on ``tests/test_hot_dataclass_shape.py``'s
hot-module list.

What this proves. Neither constructor reads a free variable; a logger bound
off one with no extra holds exactly the fields bound, one bound off a logger
with extra holds both and leaves the parent's untouched; ``opt``/``patch``
share the parent's extra and patchers without changing them, patchers run in
the order they were added; and the fields reach the record.
"""

from dataclasses import dataclass, field

from hyperdjango.logging._core import Core
from hyperdjango.logging._logger import Catcher, Logger
from hyperdjango.logging._record import LogRecord
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True)
class _Records:
    records: list[LogRecord] = field(default_factory=list)
    serializes: bool = True

    def write(self, message: str, record: LogRecord) -> None:
        self.records.append(record)

    def stop(self) -> None:
        return


def check_constructors_read_no_cells() -> None:
    for cls in (Logger, Catcher):
        free = cls.__init__.__code__.co_freevars
        check(f"{cls.__name__}.__init__ reads no closure cell", free == (), f"{free}")


def check_bind_merges_without_touching_the_parent() -> None:
    root = Logger(_core=Core())
    child = root.bind(request_id="r1")
    check(
        "a logger bound off an empty one holds exactly the bound field",
        child._extra == {"request_id": "r1"},
        f"{child._extra}",
    )
    check("and the parent still has none", root._extra == {}, f"{root._extra}")
    grandchild = child.bind(user=7, request_id="r2")
    check(
        "binding over a non-empty extra merges, the new value winning",
        grandchild._extra == {"request_id": "r2", "user": 7},
        f"{grandchild._extra}",
    )
    check(
        "and leaves the parent's extra as it was",
        child._extra == {"request_id": "r1"},
        f"{child._extra}",
    )
    check("a bound logger keeps its core", grandchild._core is root._core)


def check_opt_and_patch_share_without_changing() -> None:
    order: list[str] = []
    root = Logger(_core=Core()).bind(tenant="acme")
    first = root.patch(lambda record: order.append("first"))
    second = first.patch(lambda record: order.append("second"))
    opted = second.opt(depth=0)
    check("opt shares the extra it was built from", opted._extra is second._extra)
    check("patch shares the extra it was built from", first._extra is root._extra)
    check(
        "patchers are a tuple, extended, never mutated in place",
        isinstance(second._patchers, tuple)
        and len(first._patchers) == 1
        and len(second._patchers) == 2
        and opted._patchers is second._patchers,
    )
    sink = _Records()
    opted.add(sink, level="DEBUG", format="{message}", enqueue=False)
    opted.info("hello {}", "x", extra_field=1)
    check(
        "patchers run in the order they were added",
        order == ["first", "second"],
        f"{order}",
    )
    record = sink.records[-1] if sink.records else None
    check(
        "the bound and call fields reach the record",
        record is not None and record["extra"] == {"tenant": "acme", "extra_field": 1},
        f"{record['extra'] if record else None}",
    )
    check(
        "and the shared extra was not written into by the record",
        root._extra == {"tenant": "acme"},
        f"{root._extra}",
    )
    opted.remove()


def main() -> bool:
    check_constructors_read_no_cells()
    check_bind_merges_without_touching_the_parent()
    check_opt_and_patch_share_without_changing()
    return finish()


if __name__ == "__main__":
    run_main(main)
