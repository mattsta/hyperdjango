#!/usr/bin/env python3
"""Where ``save()``'s write-SQL template lookup spends its thread scaling.

``benchmarks/scaling``'s ``model_save_template_lookup`` row is the two memo
reads every ``save()`` runs before it touches the database: the INSERT
statement for the column subset the row supplies, and the UPDATE statement for
the model's writable columns. When that row sits short of the machine's own
control, this program says WHICH part of it is holding it there, by measuring
the path cut into the pieces it is made of, each against the same control:

* ``full`` — both lookups, the registry row's subject.
* ``insert_template`` / ``update_template`` — one half each.
* ``insert_key_build`` — ``tuple(own_list)``, the fresh key the INSERT
  path hands the table, and nothing else.
* ``meta_writable_columns`` — ``meta.writable_columns``, the PROPERTY the
  UPDATE half reads to get its key. A property is an ordinary object reached
  through the class on every access, which is the shape this interpreter
  cannot parallelise.
* ``meta_insert_cache_slot`` — ``meta._insert_sql_cache``, the same read
  through a slot descriptor instead of a property.
* ``dict_get_stored_key`` — the memo read given the key the table already
  holds, so no key is built and none is compared by value.
* ``dict_get_fresh_key`` — the same read given an equal key built per call,
  which is what the INSERT half actually does.
* ``entry_unpack`` — ``sql, cols = entry`` on the stored pair, the last thing
  a hit does before the caller has what it asked for.

Usage:
    uv run python scripts/bench_save_template_bisect.py
    uv run python scripts/bench_save_template_bisect.py --threads 1,8,24

Measured peak RSS: 120 MB (one interpreter, no fixtures, no database).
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
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import (  # noqa: E402
    Field,
    Model,
    insert_template,
    update_template,
)


class SaveRow(TimestampMixin, Model):
    """A six-column model, the width of a small API resource."""

    class Meta:
        table = "bench_save_rows"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    body: str = Field(max_length=400)
    score: int = Field(default=0)
    ratio: float = Field(default=0.0)
    flag: bool = Field(default=False)


def _warm() -> None:
    """Compile both templates once, so every measured call is a hit."""
    meta = SaveRow._meta
    insert_template(meta, tuple(list(meta.writable_columns)))
    update_template(meta, meta.writable_columns)


def make_full(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta
    own_columns = list(meta.writable_columns)  # this thread's own list

    def work(_i: int) -> None:
        insert_template(meta, tuple(own_columns))
        update_template(meta, meta.writable_columns)

    return work


def make_insert_template(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta
    own_columns = list(meta.writable_columns)  # this thread's own list

    def work(_i: int) -> None:
        insert_template(meta, tuple(own_columns))

    return work


def make_update_template(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta

    def work(_i: int) -> None:
        update_template(meta, meta.writable_columns)

    return work


def make_insert_key_build(_index: int) -> Callable[[int], None]:
    own_columns = list(SaveRow._meta.writable_columns)  # this thread's own list

    def work(_i: int) -> None:
        tuple(own_columns)

    return work


def make_meta_writable_columns(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta

    def work(_i: int) -> None:
        meta.writable_columns  # noqa: B018 — reaching it IS the measurement

    return work


def make_meta_insert_cache_slot(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta

    def work(_i: int) -> None:
        meta._insert_sql_cache  # noqa: B018 — reaching it IS the measurement

    return work


def make_dict_get_stored_key(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta
    key = next(iter(meta._insert_sql_cache))

    def work(_i: int) -> None:
        meta._insert_sql_cache.get(key)

    return work


def make_dict_get_fresh_key(_index: int) -> Callable[[int], None]:
    meta = SaveRow._meta
    own_columns = list(meta.writable_columns)  # this thread's own list

    def work(_i: int) -> None:
        meta._insert_sql_cache.get(tuple(own_columns))

    return work


def make_entry_unpack(_index: int) -> Callable[[int], None]:
    entry = next(iter(SaveRow._meta._insert_sql_cache.values()))

    def work(_i: int) -> None:
        sql, cols = entry  # noqa: F841 — unpacking IS the measurement

    return work


SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("full", make_full),
    ("insert_template", make_insert_template),
    ("update_template", make_update_template),
    ("insert_key_build", make_insert_key_build),
    ("meta_writable_columns", make_meta_writable_columns),
    ("meta_insert_cache_slot", make_meta_insert_cache_slot),
    ("dict_get_stored_key", make_dict_get_stored_key),
    ("dict_get_fresh_key", make_dict_get_fresh_key),
    ("entry_unpack", make_entry_unpack),
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--threads", default="1,8,24")
    parser.add_argument("--seconds", type=float, default=1.0)
    args = parser.parse_args()
    threads = tuple(int(part) for part in args.threads.split(",") if part.strip())

    _warm()
    control_result = measure_control(threads=threads, seconds=args.seconds)
    control = {n: control_result.speedup_at(n) for n in threads}
    print("=" * 78)
    print("save() write-SQL template lookup — where the cost is")
    print("=" * 78)
    print(
        "control (no shared state): "
        + "  ".join(f"{n}:{control[n]:.2f}x" for n in threads)
    )
    for name, make in SUBJECTS:
        result = measure_scaling(make, threads=threads, seconds=args.seconds)
        print(f"\n{name}")
        for point in result.points:
            speedup = result.speedup_at(point.threads)
            fraction = speedup / control[point.threads]
            print(
                f"  {point.threads:>3} threads  {point.ops_per_sec:>13,.0f} ops/s  "
                f"{speedup:>6.2f}x  {fraction:>6.0%} of control"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
