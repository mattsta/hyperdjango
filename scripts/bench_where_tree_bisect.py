#!/usr/bin/env python3
"""Bisect ``QuerySet._build_where_tree`` into the pieces it runs, at width.

Run: uv run python scripts/bench_where_tree_bisect.py [--seconds 1.0] [--only a b]

Why this exists
---------------
The base WHERE-tree build is what every SELECT, UPDATE, DELETE and COUNT asks
for before it reaches the compiled-SQL cache, and it measured under two times
one thread at twenty-four threads on a model with no discriminator — while the
single-table overlay built on top of it ran near eight. A whole-call row says
THAT the build does not scale; it cannot say which read inside it is the one
every thread queues on. Each arm below is one constituent of the build, called
the way the build calls it, so the arm whose fraction of the machine's control
collapses at width is the shared touch.

The arms
--------
Two shapes, because the build walks two different paths:

The EMPTY shape (``plain_where_tree``: a filterless clone of the manager) runs
``whole_empty`` = ``partition`` + ``condition_tree_empty``, where the partition
is ``aggregate_aliases`` plus two attribute reads, and the condition tree is
``root_node`` + ``annotation_aliases`` + ``nullable_columns`` +
``meta_table`` + ``raw_wheres`` plus the method-call frames. The one-thread
nanoseconds of those constituents are summed against the whole in the report,
so a piece missing from the list shows up as a gap rather than hiding.

The FILTERED shape (two keyword conditions and one exclude, what a handler
writes) adds per condition ``resolve_lookup_node`` = ``parse_lookup`` (itself
``split_lookup_key`` + ``registry_snapshots`` + ``qualify_column``) +
``lookup_to_node``, and per excluded condition ``resolve_exclude_node``.
``materialize_lookup_value`` and ``fast_cache_key`` are the two pieces the
cache-hit rows run beside the build; ``expression_rhs`` is the F() leaf the
``filter_compile_expression_rhs`` row compiles.

Every arm builds its own inputs per thread inside ``make_work`` (strings via
``own_str``) so the only thing shared between threads is what the ORM shares:
the model, its manager and metadata, the registries and module tables.

The ``was_*`` arms are the three shared touches this bisect found, in the shape
they had before they were fixed — the nullable-column table keyed by
``id(model)`` with ordinary answers, the quoting memo with ordinary strings,
and the key-parts record built through a generated frozen constructor on an
unpinned class — each to be read beside its fixed counterpart
(``nullable_table_read``, ``quote_identifier``, ``key_parts_record``) in the
same session.
"""

import argparse
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from benchmarks.scaling.core import (  # noqa: E402
    ScalingResult,
    measure_control,
    measure_scaling,
)
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from benchmarks.scaling.workloads.orm import BenchRow  # noqa: E402
from hyperdjango import query as query_module  # noqa: E402
from hyperdjango.exprcore import F  # noqa: E402
from hyperdjango.lookups import (  # noqa: E402
    LookupKeyParts,
    _get_registry_snapshots,
    _parse_lookup,
    _qualify_column,
    get_lookup,
    resolve_exclude_node,
    resolve_lookup_node,
    split_lookup_key,
)
from hyperdjango.sqlident import qi, validate_column_path  # noqa: E402
from hyperdjango.where import WhereNode, materialize_lookup_value  # noqa: E402

THREADS: tuple[int, ...] = (1, 8, 24)

type MakeWork = Callable[[int], Callable[[int], None]]


@dataclass(frozen=True, slots=True)
class Arm:
    """One constituent of the build and the whole it belongs to."""

    name: str
    make: MakeWork
    shape: str  # "empty" | "filtered" | "beside" | "before"
    whole: bool = False


# ── The empty shape: a filterless clone of the manager ───────────────────────


def make_whole_empty(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_partition(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        queryset._partition_having_conditions()

    return work


def make_aggregate_aliases(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        queryset._aggregate_annotation_aliases()

    return work


def make_condition_tree_empty(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()
    filters: list[tuple[str, object]] = []
    excludes: list[tuple[str, object]] = []

    def work(_i: int) -> None:
        queryset._build_condition_tree(filters, excludes, None, None, include_raw=True)

    return work


def make_root_node(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        WhereNode(connector="AND")

    return work


def make_annotation_aliases(_index: int) -> Callable[[int], None]:
    """The set of annotation names the condition tree hands every resolver."""
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        set(queryset._annotations.keys())

    return work


def make_nullable_columns(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        queryset._nullable_columns()

    return work


def make_meta_table(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        queryset._model._meta.table

    return work


def make_raw_wheres(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter()

    def work(_i: int) -> None:
        for _entry in queryset._raw_wheres:
            pass

    return work


# ── The filtered shape: what a handler writes ────────────────────────────────


def _filtered_queryset():
    return BenchRow.objects.filter(score__gte=1, title=own_str("row-7")).exclude(
        flag=True
    )


def make_whole_filtered(_index: int) -> Callable[[int], None]:
    queryset = _filtered_queryset()

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_resolve_lookup_node(_index: int) -> Callable[[int], None]:
    key = own_str("score__gte")
    aliases: set[str] = set()

    def work(i: int) -> None:
        resolve_lookup_node(key, i, None, None, aliases)

    return work


def make_parse_lookup(_index: int) -> Callable[[int], None]:
    key = own_str("score__gte")
    aliases: set[str] = set()

    def work(_i: int) -> None:
        _parse_lookup(key, None, None, aliases)

    return work


def make_split_lookup_key(_index: int) -> Callable[[int], None]:
    key = own_str("score__gte")

    def work(_i: int) -> None:
        split_lookup_key(key)

    return work


def make_registry_snapshots(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _get_registry_snapshots()

    return work


def make_qualify_column(_index: int) -> Callable[[int], None]:
    column = own_str("score")
    joins: dict[str, str] = {}
    aliases: set[str] = set()

    def work(_i: int) -> None:
        _qualify_column(column, None, joins, aliases)

    return work


def make_validate_column_path(_index: int) -> Callable[[int], None]:
    column = own_str("score")

    def work(_i: int) -> None:
        validate_column_path(column, source="filter")

    return work


def make_quote_identifier(_index: int) -> Callable[[int], None]:
    column = own_str("score")

    def work(_i: int) -> None:
        qi(column)

    return work


def make_key_parts_record(_index: int) -> Callable[[int], None]:
    path = (own_str("score"),)
    transforms: tuple[str, ...] = ()
    lookup = own_str("gte")

    def work(_i: int) -> None:
        LookupKeyParts(column_path=path, transforms=transforms, lookup=lookup)

    return work


def make_lookup_to_node(_index: int) -> Callable[[int], None]:
    lookup = get_lookup("gte")
    column = own_str('"score"')

    def work(i: int) -> None:
        lookup.to_node(column, i)

    return work


def make_resolve_exclude_node(_index: int) -> Callable[[int], None]:
    key = own_str("flag")
    aliases: set[str] = set()
    nullable: frozenset[str] = frozenset()

    def work(_i: int) -> None:
        resolve_exclude_node(key, True, None, None, aliases, nullable)

    return work


# ── Beside the build: what the cache-hit and F() rows add ────────────────────


def make_materialize(_index: int) -> Callable[[int], None]:
    key = own_str("score__gte")

    def work(i: int) -> None:
        materialize_lookup_value(key, i)

    return work


def make_fast_cache_key(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter(score__gte=1, title=own_str("row-7")).order_by(
        "id"
    )
    meta = BenchRow._meta

    def work(_i: int) -> None:
        queryset._fast_cache_key(meta)

    return work


def make_expression_rhs(_index: int) -> Callable[[int], None]:
    queryset = BenchRow.objects.filter(score__gt=F(own_str("ratio")))

    def work(_i: int) -> None:
        queryset._build_where_tree()

    return work


def make_nullable_table_read(_index: int) -> Callable[[int], None]:
    """The module table the nullable-column answer is memoised in, by name."""
    model = BenchRow

    def work(_i: int) -> None:
        query_module._nullable_cols_cache.get(model._meta.cache_key_prefix)

    return work


# ── The shapes these pieces had before, for a same-session A/B ───────────────
#
# A fraction of control taken in two sessions cannot attribute a change on a
# loaded host, so each fixed touch keeps its old shape here as an arm beside the
# new one. They are replicas, built the way the code built them.

#: The nullable-column table as it was: keyed by ``id(model)``, answers ordinary.
_WAS_NULLABLE: dict[int, frozenset[str]] = {
    id(BenchRow): frozenset(["".join(["ti", "tle"]), "".join(["bo", "dy"])])
}

#: The quoting memo as it was: stored names and quoted answers ordinary.
_WAS_QUOTED: dict[str, str] = {"".join(["sc", "ore"]): "".join(['"sc', 'ore"'])}


@dataclass(frozen=True, slots=True)
class _WasKeyParts:
    """``LookupKeyParts`` as it was: generated frozen constructor, class unpinned."""

    column_path: tuple[str, ...]
    transforms: tuple[str, ...]
    lookup: str


def make_was_nullable_table(_index: int) -> Callable[[int], None]:
    model = BenchRow

    def work(_i: int) -> None:
        _WAS_NULLABLE.get(id(model))

    return work


def make_was_quote_identifier(_index: int) -> Callable[[int], None]:
    column = own_str("score")

    def work(_i: int) -> None:
        _WAS_QUOTED.get(column)

    return work


def make_was_key_parts_record(_index: int) -> Callable[[int], None]:
    path = (own_str("score"),)
    transforms: tuple[str, ...] = ()
    lookup = own_str("gte")

    def work(_i: int) -> None:
        _WasKeyParts(column_path=path, transforms=transforms, lookup=lookup)

    return work


ARMS: tuple[Arm, ...] = (
    Arm("whole_empty", make_whole_empty, "empty", whole=True),
    Arm("partition", make_partition, "empty"),
    Arm("aggregate_aliases", make_aggregate_aliases, "empty"),
    Arm("condition_tree_empty", make_condition_tree_empty, "empty"),
    Arm("root_node", make_root_node, "empty"),
    Arm("annotation_aliases", make_annotation_aliases, "empty"),
    Arm("nullable_columns", make_nullable_columns, "empty"),
    Arm("meta_table", make_meta_table, "empty"),
    Arm("raw_wheres", make_raw_wheres, "empty"),
    Arm("whole_filtered", make_whole_filtered, "filtered", whole=True),
    Arm("resolve_lookup_node", make_resolve_lookup_node, "filtered"),
    Arm("parse_lookup", make_parse_lookup, "filtered"),
    Arm("split_lookup_key", make_split_lookup_key, "filtered"),
    Arm("registry_snapshots", make_registry_snapshots, "filtered"),
    Arm("qualify_column", make_qualify_column, "filtered"),
    Arm("validate_column_path", make_validate_column_path, "filtered"),
    Arm("quote_identifier", make_quote_identifier, "filtered"),
    Arm("key_parts_record", make_key_parts_record, "filtered"),
    Arm("lookup_to_node", make_lookup_to_node, "filtered"),
    Arm("resolve_exclude_node", make_resolve_exclude_node, "filtered"),
    Arm("materialize_lookup_value", make_materialize, "beside"),
    Arm("fast_cache_key", make_fast_cache_key, "beside"),
    Arm("expression_rhs", make_expression_rhs, "beside"),
    Arm("nullable_table_read", make_nullable_table_read, "beside"),
    Arm("was_nullable_table", make_was_nullable_table, "before"),
    Arm("was_quote_identifier", make_was_quote_identifier, "before"),
    Arm("was_key_parts_record", make_was_key_parts_record, "before"),
)

#: The pieces the empty build is made of, disjoint, for the sum check.
EMPTY_PARTS: tuple[str, ...] = (
    "aggregate_aliases",
    "root_node",
    "annotation_aliases",
    "nullable_columns",
    "meta_table",
    "raw_wheres",
)


def _ns_at_one(result: ScalingResult) -> float:
    return 1e9 / result.points[0].ops_per_sec


def _report(control: ScalingResult, results: dict[str, ScalingResult]) -> None:
    base = {point.threads: point.ops_per_sec for point in control.points}
    print(
        "control (no shared state): "
        + "  ".join(
            f"{p.threads}:{p.ops_per_sec / base[THREADS[0]]:.2f}x"
            for p in control.points
        )
    )
    print(f"{'arm':<26} {'ns@1':>9} {'x@8':>7} {'x@24':>7} {'%ctl@24':>8}")
    for name, result in results.items():
        first = result.points[0].ops_per_sec
        last = result.points[-1]
        mid = result.points[len(result.points) // 2]
        ratio24 = last.ops_per_sec / first
        control24 = base[last.threads] / base[THREADS[0]]
        print(
            f"{name:<26} {_ns_at_one(result):>9.0f} "
            f"{mid.ops_per_sec / first:>7.2f} {ratio24:>7.2f} "
            f"{ratio24 / control24 * 100:>7.0f}%"
        )
    if "whole_empty" in results and all(p in results for p in EMPTY_PARTS):
        parts = sum(_ns_at_one(results[p]) for p in EMPTY_PARTS)
        whole = _ns_at_one(results["whole_empty"])
        print(
            f"empty build: whole {whole:.0f} ns, constituents {parts:.0f} ns, "
            f"frames and the two partition reads {whole - parts:.0f} ns"
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--seconds", type=float, default=1.0)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--only", nargs="*", default=None)
    args = parser.parse_args()

    arms = [arm for arm in ARMS if not args.only or arm.name in args.only]
    control = measure_control(THREADS, args.seconds)
    results = {
        arm.name: measure_scaling(
            arm.make, THREADS, args.seconds, label=arm.name, repeats=args.repeats
        )
        for arm in arms
    }
    _report(control, results)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
