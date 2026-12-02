"""Bisect what a shared in-process cache hit touches, at 1/8/24 threads.

Each row is one construct of a ``LocMemCache.get`` hit or of a query-cache key
build, taken on its own and measured with
``benchmarks.scaling.core.measure_scaling`` against the same run's control, so
the rows can be compared with each other and with the ledger rows
``locmem_cache_get_shared``, ``query_cache_version_read`` and
``query_cache_hit_*``.

``shared_backend_get``      the installed backend every thread reads (fronted)
``own_backend_get``         a per-thread, uninstalled backend: the control pair
``make_cache_key``          the namespaced key a hit builds
``metric_inc_tuple``        the operation counter a hit bumps
``own_dict_shared_values``  a thread-owned dict handing back shared values
``tls_front_full_key``      the front shape by hand: slot, owned dict, full key
``qc_versions_read``        the installed version authority's read
``qc_snapshot_alloc``       the VersionSnapshot a read builds
``snapshot_frozen_written`` / ``snapshot_plain_written``  the same record with a
                            written ``__init__`` (frozen, and not)
``qc_read_coroutine``       the coroutine around a read, answering a view
``qc_make_key``             the whole key build (read, repr, MD5, f-string)
``qc_key_string``           the key build's string work alone
``qc_get``                  the manager's get on a hit

Usage: ``uv run python scripts/bench_cache_store_bisect.py [row ...]``.
Output: ``logs/bench_cache_store_bisect.txt``.
"""

import itertools
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import (  # noqa: E402
    drive_ready_coroutine,
    own_str,
)
from benchmarks.scaling.workloads.caching import (  # noqa: E402
    BACKEND_CAPACITY,
    KEYS,
    SHARED_BACKEND,
    VALUES,
)
from hyperdjango.cache import LocMemCache, _cache_op_kinds, make_cache_key  # noqa: E402
from hyperdjango.immortal import immortal, pin_class  # noqa: E402
from hyperdjango.native import _tls_get, _tls_set  # noqa: E402
from hyperdjango.native._crypto import md5_hex_truncated  # noqa: E402
from hyperdjango.query_cache import (  # noqa: E402
    _VERSION_VIEW_SLOT as _VIEW_SLOT_FOR_BENCH,
)
from hyperdjango.query_cache import (  # noqa: E402
    VersionSnapshot,
    configure_query_cache,
)
from hyperdjango.threadstate import thread_slot  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402

THREADS = (1, 8, 24)
SECONDS = 0.6
REPEATS = 3

_SLOT = thread_slot("bench.cache_store_bisect")
_GET_LABEL = immortal(("locmem", "get"))


def _own_keys() -> list[str]:
    return ["".join([key[:1], key[1:]]) for key in KEYS]


def make_shared(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())
    backend = SHARED_BACKEND

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_own(_index: int) -> Callable[[int], None]:
    backend = LocMemCache(max_size=BACKEND_CAPACITY)
    keys = _own_keys()
    for key, value in zip(keys, VALUES, strict=True):
        backend.set(key, value)
    cursor = itertools.cycle(keys)

    def work(_i: int) -> None:
        backend.get(next(cursor))

    return work


def make_key_only(_index: int) -> Callable[[int], None]:
    cursor = itertools.cycle(_own_keys())

    def work(_i: int) -> None:
        make_cache_key(next(cursor))

    return work


def make_metric_only(_index: int) -> Callable[[int], None]:
    def work(_i: int) -> None:
        _cache_op_kinds.inc_tuple(_GET_LABEL)

    return work


def make_own_dict_shared_values(_index: int) -> Callable[[int], None]:
    """A thread-owned dict returning the SHARED value objects."""
    keys = _own_keys()
    table = dict(zip(keys, VALUES, strict=True))
    cursor = itertools.cycle(["".join([k[:1], k[1:]]) for k in keys])

    def work(_i: int) -> None:
        table.get(next(cursor))

    return work


def make_front(_index: int) -> Callable[[int], None]:
    """A thread-owned front reached through a native slot, full key built."""
    front: dict[str, JSONValue] = {}
    for key, value in zip(_own_keys(), VALUES, strict=True):
        front[make_cache_key(key)] = value
    _tls_set(_SLOT, front)
    cursor = itertools.cycle(_own_keys())

    def work(_i: int) -> None:
        f = _tls_get(_SLOT)
        f.get(make_cache_key(next(cursor)))

    return work


#: The query cache the ``qc_*`` rows read: installed, as a served process's is.
_QC = configure_query_cache(backend=LocMemCache(max_size=1000), default_ttl=300)
_QC_TABLE = "bench_rows"
_QC_SQL = 'SELECT "id", "title" FROM "bench_rows" WHERE "score" >= $1 ORDER BY "id"'
_QC_RESULT = immortal([{"id": n} for n in range(10)])
_QC_KEY = drive_ready_coroutine(_QC.make_key(_QC_TABLE, _QC_SQL, (0,)))
drive_ready_coroutine(_QC.set(_QC_KEY, _QC_RESULT, 300))


def make_qc_versions_read(_index: int) -> Callable[[int], None]:
    versions = _QC._versions
    tables = (own_str(_QC_TABLE),)

    def work(_i: int) -> None:
        drive_ready_coroutine(versions.read(tables))

    return work


def make_qc_snapshot_alloc(_index: int) -> Callable[[int], None]:
    """A VersionSnapshot built from this thread's own values, and nothing else."""
    table = own_str(_QC_TABLE)

    def work(_i: int) -> None:
        VersionSnapshot(0, {table: 0})

    return work


@dataclass(frozen=True, slots=True, init=False)
class _FrozenWritten:
    generation: int
    versions: dict[str, int]

    def __init__(self, generation: int, versions: dict[str, int]) -> None:
        object.__setattr__(self, "generation", generation)
        object.__setattr__(self, "versions", versions)


@dataclass(slots=True, init=False)
class _PlainWritten:
    generation: int
    versions: dict[str, int]

    def __init__(self, generation: int, versions: dict[str, int]) -> None:
        self.generation = generation
        self.versions = versions


pin_class(_FrozenWritten)
pin_class(_PlainWritten)


def make_snapshot_frozen_written(_index: int) -> Callable[[int], None]:
    table = own_str(_QC_TABLE)

    def work(_i: int) -> None:
        _FrozenWritten(0, {table: 0})

    return work


def make_snapshot_plain_written(_index: int) -> Callable[[int], None]:
    table = own_str(_QC_TABLE)

    def work(_i: int) -> None:
        _PlainWritten(0, {table: 0})

    return work


def make_qc_read_coroutine(_index: int) -> Callable[[int], None]:
    """The coroutine a read is, around an answer from this thread's view."""
    versions = _QC._versions
    tables = (own_str(_QC_TABLE),)
    drive_ready_coroutine(versions.read(tables))
    view = _tls_get(_VIEW_SLOT_FOR_BENCH)[versions]

    async def read() -> dict[str, int]:
        return view

    def work(_i: int) -> None:
        drive_ready_coroutine(read())

    return work


def make_qc_make_key(_index: int) -> Callable[[int], None]:
    sql = own_str(_QC_SQL)
    table = own_str(_QC_TABLE)
    params = (0,)

    def work(_i: int) -> None:
        drive_ready_coroutine(_QC.make_key(table, sql, params))

    return work


def make_qc_key_string(_index: int) -> Callable[[int], None]:
    """make_key's string work alone: the repr, the encode, the MD5, the f-string."""
    sql = own_str(_QC_SQL)
    table = own_str(_QC_TABLE)
    params = (0,)

    def work(_i: int) -> None:
        raw = f"{sql}:{params}"
        h = md5_hex_truncated(raw.encode(), 16)
        f"qc:g{0}:{table}:v{0}:{h}"

    return work


def make_qc_get(_index: int) -> Callable[[int], None]:
    key = own_str(_QC_KEY)

    def work(_i: int) -> None:
        drive_ready_coroutine(_QC.get(key))

    return work


ROWS: dict[str, Callable[[int], Callable[[int], None]]] = {
    "qc_versions_read": make_qc_versions_read,
    "qc_snapshot_alloc": make_qc_snapshot_alloc,
    "qc_read_coroutine": make_qc_read_coroutine,
    "snapshot_frozen_written": make_snapshot_frozen_written,
    "snapshot_plain_written": make_snapshot_plain_written,
    "qc_make_key": make_qc_make_key,
    "qc_key_string": make_qc_key_string,
    "qc_get": make_qc_get,
    "shared_backend_get": make_shared,
    "own_backend_get": make_own,
    "make_cache_key": make_key_only,
    "metric_inc_tuple": make_metric_only,
    "own_dict_shared_values": make_own_dict_shared_values,
    "tls_front_full_key": make_front,
}


def main() -> int:
    only = set(sys.argv[1:])
    lines: list[str] = []
    control = measure_control(THREADS, SECONDS)
    lines.append(
        "control: " + "  ".join(f"{n}:{control.speedup_at(n):.2f}x" for n in THREADS)
    )
    for name, make in ROWS.items():
        if only and name not in only:
            continue
        result = measure_scaling(make, THREADS, SECONDS, name, REPEATS)
        cells = []
        for n in THREADS:
            frac = result.speedup_at(n) / control.speedup_at(n)
            ops = next(p.ops_per_sec for p in result.points if p.threads == n)
            cells.append(f"{n}:{ops:>12,.0f} {frac:>5.0%}")
        lines.append(f"{name:<26} " + "  ".join(cells))
        print(lines[-1], flush=True)
    out = Path("logs/bench_cache_store_bisect.txt")
    out.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
