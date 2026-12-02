"""What a compiled-SQL cache hit costs at width, taken apart one step at a time.

``QuerySet._build_select`` on a cache HIT does four things: read the model's
metadata, build a structural key, read one process-wide dict with it, and
collect the bind values the template's ``$N`` markers stand for. Every ORM call
that reaches PostgreSQL runs it, so the ledger's ``compiled_sql_cache_hit`` row
sits under the whole data layer — and it sat at a sixth of this machine's
control curve, unmoved by adding threads.

This file is the bisection tool for that row. Every arm below is measured in ONE
process, one after another, so an answer does not depend on the machine being
equally busy an hour apart — which on a shared build host it never is. The arms
are written so that any two of them differ in exactly one thing.

``to_sql``              the shipped shape: the public compile preview, which is
                        ``_build_select`` plus the ``CompiledQuery`` record.
``build_select``        the same without the record, so the record's cost is
                        the difference.
``cache_key``           ``_fast_cache_key`` alone — the metadata read, the
                        native WHERE fingerprint and the tuple they go into.
``where_key``           ``_fast_where_key`` alone: the native call and the
                        mixin key, with the surrounding tuple removed.
``native_hash``         the native fingerprint call and nothing else, with the
                        binding in a local so not even the module global is
                        read. The floor for the key half.
``dict_get``            one ``dict.get`` on the real cache with a key built
                        once, which is the lock-free read the design is built
                        on, with everything else stripped away.
``dict_get_own``        the same read against a dict this thread built holding
                        the same template. Against ``dict_get`` it prices
                        sharing the DICT; against ``dict_get_ordinary`` it
                        prices sharing the TEMPLATE.
``dict_get_ordinary``   the shared dict holding an ORDINARY copy of the
                        template — the pre-fix shape, object for object.
``dict_get_shared_identity_key``
                        the shared cache read with the key object it already
                        stores, so the lookup takes the identity fast path.
``dict_get_own_fresh_key``
                        the own dict read with a freshly built equal key. With
                        the two above it makes a square: shared/own dict against
                        identity/value key comparison, so the cost of each axis
                        is read off the square rather than guessed.
``collect_params``      ``_collect_where_params`` alone: the passthrough-suffix
                        table read and the two filter loops.
``meta_read``           ``self._model._meta.table`` per call and nothing else.
                        The smallest statement of the metadata fall-through.
``compiled_query``      constructing the ``CompiledQuery`` record over a
                        pinned template and a fresh parameter list.

Every arm gives each thread its own queryset and its own filter values, so the
only things the threads share are the cache, the model and its metadata — which
is what an application shares and therefore what is being asked about.

Usage:
    uv run python scripts/bench_compiled_sql_hit_scaling.py --label before
    uv run python scripts/bench_compiled_sql_hit_scaling.py --label after
    uv run python scripts/bench_compiled_sql_hit_scaling.py --compare before after
    uv run python scripts/bench_compiled_sql_hit_scaling.py --only dict_get dict_get_own

Writes ``logs/compiled_sql_hit_scaling_<label>.json`` and prints the table.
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

from hyperdjango import query as query_mod  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model  # noqa: E402
from hyperdjango.query import CompiledQuery  # noqa: E402

LOGS = HERE.parent / "logs"
THREADS: tuple[int, ...] = (1, 8, 24)


class HitRow(TimestampMixin, Model):
    """The row shape the scaling workload uses, so the two are comparable."""

    class Meta:
        table = "bench_compiled_sql_hit"

    id: int = Field(primary_key=True)
    title: str = Field(max_length=80)
    score: int = Field(default=0)
    flag: bool = Field(default=False)


def _own_title() -> str:
    """A string equal to the literal but not the interned object itself."""
    text = "row-7"
    return "".join([text[:1], text[1:]])


def _queryset():
    """One thread's own queryset over the shared model."""
    return HitRow.objects.filter(score__gte=1, title=_own_title()).order_by("id")


def _warm() -> None:
    """Fill the cache for this shape, so every measured call is a hit."""
    _queryset().to_sql()


# ---------------------------------------------------------------------------
# The arms
# ---------------------------------------------------------------------------


def make_to_sql(_index: int) -> Callable[[int], None]:
    queryset = _queryset()
    _warm()

    def work(_i: int) -> None:
        queryset.to_sql()

    return work


def make_build_select(_index: int) -> Callable[[int], None]:
    queryset = _queryset()
    _warm()
    build = queryset._build_select

    def work(_i: int) -> None:
        build()

    return work


def make_cache_key(_index: int) -> Callable[[int], None]:
    queryset = _queryset()
    _warm()
    fast_cache_key = queryset._fast_cache_key
    model = queryset._model

    def work(_i: int) -> None:
        fast_cache_key(model._meta)

    return work


def make_where_key(_index: int) -> Callable[[int], None]:
    queryset = _queryset()
    _warm()
    fast_where_key = queryset._fast_where_key

    def work(_i: int) -> None:
        fast_where_key()

    return work


def make_native_hash(_index: int) -> Callable[[int], None]:
    """The native fingerprint call with the binding already in a local."""
    queryset = _queryset()
    _warm()
    native_hash = query_mod._native_where_hash
    filters = queryset._filters
    excludes = queryset._excludes

    def work(_i: int) -> None:
        native_hash(filters, excludes)

    return work


def make_dict_get(_index: int) -> Callable[[int], None]:
    """The lock-free read the whole design rests on, with a key built once."""
    queryset = _queryset()
    _warm()
    key = queryset._fast_cache_key(queryset._model._meta)
    cache = query_mod._compiled_sql_cache

    def work(_i: int) -> None:
        cache.get(key)

    return work


def make_dict_get_own(_index: int) -> Callable[[int], None]:
    """The same read against a dict this thread owns, holding the same template.

    The ceiling for the read: nothing on the path another thread can see except
    the template, which is pinned.
    """
    queryset = _queryset()
    _warm()
    key = queryset._fast_cache_key(queryset._model._meta)
    cache = {key: query_mod._compiled_sql_cache[key]}

    def work(_i: int) -> None:
        cache.get(key)

    return work


def _ordinary_cache() -> tuple[dict[object, str], object]:
    """ONE pinned dict holding an ORDINARY copy of the template, built once.

    Built at module level rather than inside ``make_work``, because a dict and a
    string built per thread would be exactly what this arm is trying not to
    measure: the point is that every thread reads the SAME unpinned string, the
    way the cache read it before the pin.

    The copy is made by joining slices, which forces a new object — ``str(s)``
    and ``s[:]`` both hand back the very object they were given.
    """
    _warm()
    queryset = _queryset()
    key = queryset._fast_cache_key(queryset._model._meta)
    pinned = query_mod._compiled_sql_cache[key]
    ordinary = "".join([pinned[:1], pinned[1:]])
    return immortal({key: ordinary}), immortal(key)


_ORDINARY_CACHE, _ORDINARY_KEY = _ordinary_cache()


def make_dict_get_ordinary(_index: int) -> Callable[[int], None]:
    """The shared dict holding an ORDINARY copy of the template — the old shape.

    Against ``dict_get`` (same dict shape, pinned template) the difference is
    exactly one reference count on the returned string per call.
    """
    cache = _ORDINARY_CACHE
    key = _ORDINARY_KEY

    def work(_i: int) -> None:
        cache.get(key)

    return work


def make_dict_get_shared_identity_key(_index: int) -> Callable[[int], None]:
    """The shared cache read with the key object the cache itself stores.

    ``dict_get`` passes a freshly built key, so the lookup compares two equal
    tuples element by element; this one passes the stored object, so the lookup
    takes the identity fast path. The pair separates "reading a shared dict"
    from "comparing a key against what a shared dict holds", which are different
    problems with different fixes.
    """
    _warm()
    queryset = _queryset()
    fresh = queryset._fast_cache_key(queryset._model._meta)
    cache = query_mod._compiled_sql_cache
    stored = next(k for k in cache if k == fresh)

    def work(_i: int) -> None:
        cache.get(stored)

    return work


def make_dict_get_own_fresh_key(_index: int) -> Callable[[int], None]:
    """This thread's own dict, read with a freshly built equal key.

    The other half of the pair above: own dict, value comparison.
    """
    _warm()
    queryset = _queryset()
    key = queryset._fast_cache_key(queryset._model._meta)
    fresh = queryset._fast_cache_key(queryset._model._meta)
    cache = {key: query_mod._compiled_sql_cache[key]}

    def work(_i: int) -> None:
        cache.get(fresh)

    return work


def _string_keyed_cache() -> tuple[dict[str, str], str]:
    """ONE pinned, shared dict of the same size whose keys are STRINGS.

    The square above says a shared dict does not scale even when the dict and
    everything in it is immortal, and that the key comparison is not the reason.
    That leaves the dict's own read path, and on this interpreter a dict's read
    path depends on its KEYS: a table whose keys are all strings has a
    specialised lookup, and one holding anything else does not. This arm is the
    control for that, built the same size and read the same way as the real
    cache — the only difference is the type of the key.
    """
    _warm()
    entries = {
        f"csh:{index}:{key!r}": value
        for index, (key, value) in enumerate(query_mod._compiled_sql_cache.items())
    }
    probe = next(iter(entries))
    return immortal(entries), immortal(probe)


_STRING_CACHE, _STRING_PROBE = _string_keyed_cache()


def make_dict_get_shared_str_key(_index: int) -> Callable[[int], None]:
    """The shared string-keyed dict, read with this thread's own equal key."""
    cache = _STRING_CACHE
    probe = "".join([_STRING_PROBE[:1], _STRING_PROBE[1:]])

    def work(_i: int) -> None:
        cache.get(probe)

    return work


def make_lookup_tuple_key(_index: int) -> Callable[[int], None]:
    """Build the structural key and read the real cache with it — as shipped.

    The whole addressing half of a hit in one arm, so the string-keyed
    alternative below is compared against it and not against a fragment.
    """
    queryset = _queryset()
    _warm()
    meta = queryset._model._meta
    fast_cache_key = queryset._fast_cache_key
    cache = query_mod._compiled_sql_cache

    def work(_i: int) -> None:
        cache.get(fast_cache_key(meta))

    return work


def make_lookup_str_key(_index: int) -> Callable[[int], None]:
    """The same addressing with a STRING key, against a string-keyed dict.

    The key is built the way the compact path builds its tuple — the metadata
    identity, the native WHERE fingerprint, the ordering and whether a LIMIT is
    present — formatted into one string instead of packed into one tuple. The
    difference from ``lookup_tuple_key`` is the cost of formatting against the
    cost of a shared dict that cannot take the string lookup path.
    """
    queryset = _queryset()
    _warm()
    meta = queryset._model._meta
    fast_where_key = queryset._fast_where_key
    cache = _STRING_CACHE
    meta_id = id(meta)

    def work(_i: int) -> None:
        cache.get(
            f"{meta_id}\x1f{fast_where_key()}\x1f{queryset._ordering}"
            f"\x1f{queryset._limit is not None}"
        )

    return work


# ---------------------------------------------------------------------------
# The key-construction candidates
#
# A string-keyed cache is only a fix if building the string costs no more than
# building the tuple did, and the four arms below are that comparison. They all
# name exactly the same query shape — the metadata identity, the native WHERE
# fingerprint, the ordering and whether a LIMIT is present — and differ only in
# how the characters are put together, so the difference between any two of them
# is the construction and nothing else. `key_build_tuple` is the shape that
# shipped before, measured in the same process on the same machine, which is
# what the single-thread acceptance is read against.
# ---------------------------------------------------------------------------


def make_key_build_tuple(_index: int) -> Callable[[int], None]:
    """The compact four-element tuple the cache was keyed by before."""
    queryset = _queryset()
    _warm()
    meta = queryset._model._meta
    fast_where_key = queryset._fast_where_key

    def work(_i: int) -> None:
        (
            id(meta),
            fast_where_key(),
            queryset._ordering,
            queryset._limit is not None,
        )

    return work


def make_key_build_str_decimal(_index: int) -> Callable[[int], None]:
    """One f-string over the raw parts: decimal identities, tuple repr.

    The shape the first string-keyed prototype used. It formats two
    sixty-four-bit integers into decimal and reprs the ordering tuple on every
    call, and it is here so the cheaper shapes below are read against a
    candidate rather than only against the tuple.
    """
    queryset = _queryset()
    _warm()
    meta = queryset._model._meta
    fast_where_key = queryset._fast_where_key
    meta_id = id(meta)

    def work(_i: int) -> None:
        (
            f"{meta_id}\x1f{fast_where_key()}\x1f{queryset._ordering}"
            f"\x1f{queryset._limit is not None}"
        )

    return work


def make_key_build_str_hex(_index: int) -> Callable[[int], None]:
    """The shipped shape: a prefix and an ordering already rendered, hash in hex.

    The model's identity and the ordering are decided before the query runs, so
    neither is formatted here — the prefix is the string the model's metadata
    carries and the ordering is the string the queryset rendered when
    ``order_by`` was applied. What is left per call is the fingerprint, and hex
    is the cheapest base CPython formats an integer in.
    """
    queryset = _queryset()
    _warm()
    fast_where_key = queryset._fast_where_key
    prefix = f"{queryset._model._meta.table}#{id(queryset._model._meta):x}#"
    ordering = repr(queryset._ordering)

    def work(_i: int) -> None:
        f"{prefix}{fast_where_key():x}\x1f{ordering}\x1f{queryset._limit is not None}"

    return work


def make_key_build_str_join(_index: int) -> Callable[[int], None]:
    """The same parts through ``str.join`` instead of an f-string."""
    queryset = _queryset()
    _warm()
    fast_where_key = queryset._fast_where_key
    prefix = f"{queryset._model._meta.table}#{id(queryset._model._meta):x}#"
    ordering = repr(queryset._ordering)

    def work(_i: int) -> None:
        "\x1f".join(
            (
                prefix,
                format(fast_where_key(), "x"),
                ordering,
                "L" if queryset._limit is not None else "",
            )
        )

    return work


def make_lookup_str_key_hex(_index: int) -> Callable[[int], None]:
    """The winning construction read against a shared string-keyed dict.

    The counterpart to ``lookup_tuple_key``: the whole addressing half of a
    cache hit, built and looked up, with a string key.
    """
    queryset = _queryset()
    _warm()
    fast_where_key = queryset._fast_where_key
    prefix = f"{queryset._model._meta.table}#{id(queryset._model._meta):x}#"
    ordering = repr(queryset._ordering)
    cache = _STRING_CACHE

    def work(_i: int) -> None:
        cache.get(
            f"{prefix}{fast_where_key():x}\x1f{ordering}"
            f"\x1f{queryset._limit is not None}"
        )

    return work


def make_mixin_call(_index: int) -> Callable[[int], None]:
    """``self._mixin_cache_key()`` and nothing else.

    The method body returns the empty tuple, so whatever this costs is the
    method CALL: finding the function on the shared class and calling it. Every
    cache-key build runs it once, and a mixin QuerySet overrides it, so it
    cannot simply be deleted.
    """
    queryset = _queryset()
    _warm()

    def work(_i: int) -> None:
        queryset._mixin_cache_key()

    return work


def make_instance_attrs(_index: int) -> Callable[[int], None]:
    """The four instance attributes ``_fast_where_key`` reads, and nothing else.

    A QuerySet has an instance dictionary rather than slots, so these should be
    per-thread reads. This arm is the control that says so — or does not.
    """
    queryset = _queryset()
    _warm()

    def work(_i: int) -> None:
        if queryset._has_q or queryset._raw_wheres:
            raise AssertionError
        if queryset._filters is None or queryset._excludes is None:
            raise AssertionError

    return work


def make_collect_params(_index: int) -> Callable[[int], None]:
    queryset = _queryset()
    _warm()
    collect = queryset._collect_where_params

    def work(_i: int) -> None:
        collect()

    return work


def make_meta_read(_index: int) -> Callable[[int], None]:
    """One metadata fall-through per call, and nothing else."""
    queryset = _queryset()
    _warm()

    def work(_i: int) -> None:
        if queryset._model._meta.table is None:
            raise AssertionError

    return work


def make_compiled_query(_index: int) -> Callable[[int], None]:
    """Building the record ``to_sql`` returns, over a pinned template."""
    queryset = _queryset()
    _warm()
    sql, params = queryset._build_select()

    def work(_i: int) -> None:
        CompiledQuery(sql=sql, params=list(params), kind="SELECT")

    return work


_SUBJECTS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("to_sql", make_to_sql),
    ("build_select", make_build_select),
    ("cache_key", make_cache_key),
    ("where_key", make_where_key),
    ("native_hash", make_native_hash),
    ("dict_get", make_dict_get),
    ("dict_get_own", make_dict_get_own),
    ("dict_get_ordinary", make_dict_get_ordinary),
    ("dict_get_shared_identity_key", make_dict_get_shared_identity_key),
    ("dict_get_own_fresh_key", make_dict_get_own_fresh_key),
    ("dict_get_shared_str_key", make_dict_get_shared_str_key),
    ("lookup_tuple_key", make_lookup_tuple_key),
    ("lookup_str_key", make_lookup_str_key),
    ("key_build_tuple", make_key_build_tuple),
    ("key_build_str_decimal", make_key_build_str_decimal),
    ("key_build_str_hex", make_key_build_str_hex),
    ("key_build_str_join", make_key_build_str_join),
    ("lookup_str_key_hex", make_lookup_str_key_hex),
    ("mixin_call", make_mixin_call),
    ("instance_attrs", make_instance_attrs),
    ("collect_params", make_collect_params),
    ("meta_read", make_meta_read),
    ("compiled_query", make_compiled_query),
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
    print(f"compiled-SQL hit scaling — {report.label} ({report.seconds}s per point)")
    ctl = " ".join(f"{n}:{v:.2f}x" for n, v in report.control_speedup.items())
    print(f"  control (no shared state): {ctl}")
    for curve in report.curves:
        print(f"  {curve.subject}:")
        for n in report.threads:
            fraction = (
                curve.speedup[n] / report.control_speedup[n] * 100.0
                if report.control_speedup[n]
                else 0.0
            )
            print(
                f"    {n:>2} threads  {curve.ops_per_sec[n]:>14,.0f} ops/s"
                f"  {curve.ns_per_op[n]:>9,.0f} ns/op  {curve.speedup[n]:.2f}x"
                f"  {fraction:>5.0f}% of control"
            )


def _load(label: str) -> dict[str, object]:
    return json.loads((LOGS / f"compiled_sql_hit_scaling_{label}.json").read_text())


def compare(before: str, after: str) -> int:
    a = _load(before)
    b = _load(after)
    worst = 0.0
    print(f"compiled-SQL hit scaling — {before} → {after}")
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
    out = LOGS / f"compiled_sql_hit_scaling_{args.label}.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str))
    print(f"→ {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
