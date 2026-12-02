#!/usr/bin/env python3
"""Where the filter chain's thread-scaling cost sits, step by step.

``benchmarks/scaling``'s ``compiled_sql_cache_hit`` row compiles a SELECT off a
queryset built ONCE per thread; ``compiled_sql_cache_hit_own_qs`` builds the
chain inside the measured call, the way a request handler does. The gap between
the two rows is the CONSTRUCTION — ``Model.objects.filter(...).order_by(...)``
— and when the second row sits far below the first, the construction owns the
ceiling rather than the compile.

This program cuts that construction into the steps it is made of and measures
each against the same control, so the arms sum to the whole and a result is
attributable:

* ``full`` — the whole registry row: manager, filter, order_by, to_sql.
* ``chain_no_sql`` — the same without the compile; ``to_sql_hoisted`` is the
  compile without the chain. The two bracket the subject.
* ``manager_read`` — ``Model.objects``, the shared queryset a chain starts at.
* ``meta_read`` / ``meta_custom_columns`` — the model tables ``filter()``
  consults before it looks at a single condition.
* ``normalize_conditions`` — the whole keyword-argument normalisation, and
  under it ``is_pk_alias``, ``materialize_value``, ``split_lookup_key`` and
  ``registry_snapshots``, which is what every key parse reaches first.
* ``key_is_value_dependent`` / ``is_inline_filter_value``, and
  ``inline_rhs_scans`` — the four generator scans ``filter()`` runs over its
  own arguments before it returns, individually and together.
* ``filter_list_carry`` — carrying the previous step's condition list, and
  under it the one-variable probe that says why that costs what it does:
  ``list_copy_shared_empty`` against ``list_copy_own_empty`` (the same copy of
  a list the thread owns) and ``list_new_when_empty`` (not copying at all).
* ``clone`` — ``_clone`` carrying seventeen fields forward, and
  ``queryset_ctor`` the constructor underneath it.
* ``expressions_import`` — the module import ``filter()`` used to execute per
  call, kept as an arm so the cost of putting one back is visible.
* ``order_by_only`` and ``validate_identifier`` — the ordering half.

Usage:
    uv run python scripts/bench_filter_chain_bisect.py
    uv run python scripts/bench_filter_chain_bisect.py --threads 1,8,24
    uv run python scripts/bench_filter_chain_bisect.py --only filter_only,clone

Measured peak RSS: 130 MB (one interpreter, no fixtures, no database).
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango.expressions import Q  # noqa: E402
from hyperdjango.lookups import (  # noqa: E402
    _get_registry_snapshots,
    key_is_value_dependent,
    split_lookup_key,
)
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query import (  # noqa: E402
    QuerySet,
    _is_inline_filter_value,
    _is_pk_alias,
    _normalize_conditions,
    _q_has_inline_value,
)
from hyperdjango.sqlident import validate_identifier  # noqa: E402
from hyperdjango.where import materialize_lookup_value  # noqa: E402


class ChainRow(Model):
    """A six-column model, the width of a small API resource."""

    class Meta:
        table = "bench_filter_chain_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    body: str = Field(max_length=400)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)


def make_full(_index: int) -> Callable[[int], None]:
    title = own_str("row-7")
    model = ChainRow

    def work(_i: int) -> None:
        model.objects.filter(score__gte=1, title=title).order_by("id").to_sql()

    return work


def make_chain_no_sql(_index: int) -> Callable[[int], None]:
    """The construction with the compile taken off the end."""
    title = own_str("row-7")
    model = ChainRow

    def work(_i: int) -> None:
        model.objects.filter(score__gte=1, title=title).order_by("id")

    return work


def make_filter_only(_index: int) -> Callable[[int], None]:
    """``filter()`` alone, off a queryset this thread already holds."""
    title = own_str("row-7")
    queryset = ChainRow.objects

    def work(_i: int) -> None:
        queryset.filter(score__gte=1, title=title)

    return work


def make_inline_rhs_scans(_index: int) -> Callable[[int], None]:
    """The four generator scans ``filter()`` runs over its own arguments.

    Written out exactly as ``filter()`` runs them, over the same two keyword
    conditions and the same two empty positional sequences, so the arm answers
    whether the scans themselves are the residue or merely accompany it.
    """
    title = own_str("row-7")
    conditions = {"score__gte": 1, "title": title}
    args: tuple[object, ...] = ()
    pk_groups: list[object] = []

    def work(_i: int) -> None:
        _ = (
            any(_is_inline_filter_value(v) for v in conditions.values())
            or any(key_is_value_dependent(k) for k in conditions)
            or any(isinstance(a, Q) and _q_has_inline_value(a) for a in args)
            or any(_q_has_inline_value(g) for g in pk_groups)
        )

    return work


def make_filter_list_carry(_index: int) -> Callable[[int], None]:
    """Copying the existing condition list and appending this call's."""
    title = own_str("row-7")
    conditions = {"score__gte": 1, "title": title}
    existing = ChainRow.objects._filters

    def work(_i: int) -> None:
        carried = list(existing)
        carried.extend(conditions.items())

    return work


def make_list_copy_shared_empty(_index: int) -> Callable[[int], None]:
    """``list()`` over the SHARED empty list the manager holds.

    Pinned, and pinning is known not to help a COPY: the copy takes the
    container's lock. This arm and the two below are the one-variable probe.
    """
    existing = ChainRow.objects._filters

    def work(_i: int) -> None:
        list(existing)

    return work


def make_list_copy_own_empty(_index: int) -> Callable[[int], None]:
    """``list()`` over an empty list this thread owns — the control for it."""
    existing: list[object] = []

    def work(_i: int) -> None:
        list(existing)

    return work


def make_list_new_when_empty(_index: int) -> Callable[[int], None]:
    """The shape that skips the copy when there is nothing to copy."""
    existing = ChainRow.objects._filters

    def work(_i: int) -> None:
        _ = list(existing) if existing else []

    return work


def make_order_by_only(_index: int) -> Callable[[int], None]:
    title = own_str("row-7")
    queryset = ChainRow.objects.filter(score__gte=1, title=title)

    def work(_i: int) -> None:
        queryset.order_by("id")

    return work


def make_to_sql_hoisted(_index: int) -> Callable[[int], None]:
    """The registry's ``compiled_sql_cache_hit`` row, for the bracket."""
    title = own_str("row-7")
    queryset = ChainRow.objects.filter(score__gte=1, title=title).order_by("id")

    def work(_i: int) -> None:
        queryset.to_sql()

    return work


def make_manager_read(_index: int) -> Callable[[int], None]:
    model = ChainRow

    def work(_i: int) -> None:
        model.objects  # noqa: B018 — reaching it IS the measurement

    return work


def make_meta_read(_index: int) -> Callable[[int], None]:
    model = ChainRow

    def work(_i: int) -> None:
        model._meta  # noqa: B018 — reaching it IS the measurement

    return work


def make_meta_custom_columns(_index: int) -> Callable[[int], None]:
    meta = ChainRow._meta

    def work(_i: int) -> None:
        meta.custom_field_columns  # noqa: B018 — the read IS the measurement

    return work


def make_normalize_conditions(_index: int) -> Callable[[int], None]:
    """The keyword-argument normalisation, over this thread's own dict."""
    title = own_str("row-7")
    meta = ChainRow._meta
    gte = own_str("score__gte")
    name = own_str("title")

    def work(_i: int) -> None:
        _normalize_conditions({gte: 1, name: title}, meta)

    return work


def make_is_pk_alias(_index: int) -> Callable[[int], None]:
    meta = ChainRow._meta
    gte = own_str("score__gte")
    name = own_str("title")

    def work(_i: int) -> None:
        _is_pk_alias(gte, meta)
        _is_pk_alias(name, meta)

    return work


def make_materialize_value(_index: int) -> Callable[[int], None]:
    gte = own_str("score__gte")
    name = own_str("title")
    title = own_str("row-7")

    def work(_i: int) -> None:
        materialize_lookup_value(gte, 1)
        materialize_lookup_value(name, title)

    return work


def make_registry_snapshots(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _get_registry_snapshots()

    return work


def make_split_lookup_key(_index: int) -> Callable[[int], None]:
    gte = own_str("score__gte")

    def work(_i: int) -> None:
        split_lookup_key(gte)

    return work


def make_key_is_value_dependent(_index: int) -> Callable[[int], None]:
    gte = own_str("score__gte")
    name = own_str("title")

    def work(_i: int) -> None:
        key_is_value_dependent(gte)
        key_is_value_dependent(name)

    return work


def make_is_inline_filter_value(_index: int) -> Callable[[int], None]:
    title = own_str("row-7")

    def work(_i: int) -> None:
        _is_inline_filter_value(1)
        _is_inline_filter_value(title)

    return work


def make_clone(_index: int) -> Callable[[int], None]:
    """``_clone`` carrying the chain forward, with a filter list to place."""
    queryset = ChainRow.objects
    filters = [("score__gte", 1), ("title", own_str("row-7"))]

    def work(_i: int) -> None:
        queryset._clone(filters=filters)

    return work


def make_queryset_ctor(_index: int) -> Callable[[int], None]:
    """The constructor ``_clone`` calls, with nothing carried forward."""
    model = ChainRow
    cls = QuerySet

    def work(_i: int) -> None:
        cls(model_class=model)

    return work


def make_expressions_import(_index: int) -> Callable[[int], None]:
    """The module import ``filter()`` and ``exclude()`` run per call.

    Spelled through ``__import__`` rather than an import statement so the
    benchmark does not itself carry an import inside a function; this is what
    the statement compiles to, minus the two attribute loads after it.
    """
    importer = __import__
    namespace = globals()
    names = ("Exists", "NotExists")

    def work(_i: int) -> None:
        importer("hyperdjango.expressions", namespace, namespace, names, 0)

    return work


def make_validate_identifier(_index: int) -> Callable[[int], None]:
    """The identifier gate ``order_by()`` runs per ordering token."""
    name = own_str("id")

    def work(_i: int) -> None:
        validate_identifier(name, kind="alias", source="order_by")

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("full", make_full),
    ("chain_no_sql", make_chain_no_sql),
    ("to_sql_hoisted", make_to_sql_hoisted),
    ("filter_only", make_filter_only),
    ("inline_rhs_scans", make_inline_rhs_scans),
    ("filter_list_carry", make_filter_list_carry),
    ("list_copy_shared_empty", make_list_copy_shared_empty),
    ("list_copy_own_empty", make_list_copy_own_empty),
    ("list_new_when_empty", make_list_new_when_empty),
    ("order_by_only", make_order_by_only),
    ("manager_read", make_manager_read),
    ("meta_read", make_meta_read),
    ("meta_custom_columns", make_meta_custom_columns),
    ("normalize_conditions", make_normalize_conditions),
    ("is_pk_alias", make_is_pk_alias),
    ("materialize_value", make_materialize_value),
    ("registry_snapshots", make_registry_snapshots),
    ("split_lookup_key", make_split_lookup_key),
    ("key_is_value_dependent", make_key_is_value_dependent),
    ("is_inline_filter_value", make_is_inline_filter_value),
    ("clone", make_clone),
    ("queryset_ctor", make_queryset_ctor),
    ("expressions_import", make_expressions_import),
    ("validate_identifier", make_validate_identifier),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument(
        "--only",
        default="",
        help="comma-separated arm names; the default measures every arm",
    )
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())
    wanted = frozenset(p for p in args.only.split(",") if p.strip())
    subjects = tuple(s for s in SUBJECTS if not wanted or s[0] in wanted)
    if wanted:
        missing = wanted - {name for name, _ in SUBJECTS}
        if missing:
            raise SystemExit(f"no such arm: {', '.join(sorted(missing))}")

    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("QuerySet.filter() — where the construction cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )

    for name, make in subjects:
        result = measure_scaling(make, threads=threads, seconds=args.seconds)
        print(f"\n{name}")
        for point in result.points:
            speedup = result.speedup_at(point.threads)
            fraction = speedup / control[point.threads]
            print(
                f"  {point.threads:>3} threads  {point.ops_per_sec:>13,.0f} "
                f"ops/s  {1e9 / point.ops_per_sec:>9,.0f} ns/op  "
                f"{speedup:>6.2f}x  {fraction:>6.0%} of control"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
