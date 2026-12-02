"""One answer to "how many connections is this process's pool".

Two numbers used to answer it. ``database`` sized the pool from the worker
count the native server actually starts — ``resolve_thread_count().resolved``
plus headroom plus the off-loop executor's slots — and always passed that
number to ``_db_configure`` as an explicit size. ``hyper doctor`` computed
``min(max(cpu_count * 2, 32), 128)`` instead and called it "the SAME formula
the native layer uses". It was not: the native auto-tune it copied sat behind
a branch that could never be taken, because every caller passes a size. So on
any machine where ``cpu_count * 2`` differs from the derived worker budget —
which is every machine that is not a 32-to-64-core host with the offload
executor at exactly the right size — both pool checks graded a pool the
process did not have, including the one check that exists to catch the
pg.zig pool/thread deadlock.

``capacity.resolve_pool_size`` is now the one equation, pure and given every
input, and ``database.resolve_pool_capacity`` is the one place that gathers
those inputs from settings. ``Database.__init__`` and both doctor checks read
it. The dead auto-tune is gone from ``_db_configure``, which now refuses a
size outside 1..1024 rather than quietly substituting a different pool.

This test connects a real pool on a simulated machine and asserts that the
number the doctor reports is the number the running pool holds. Reverting the
doctor to its own formula makes the doctor's number disagree with
``_db_pool_stats``; restoring the Zig auto-tune makes an out-of-range size
silently produce a pool instead of raising.

# hyper-test: db_isolated
"""

from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import Iterator
from unittest.mock import patch

from hyperdjango._hyperdjango_native import _db_configure, _db_pool_stats

from hyperdjango.capacity import (
    POOL_DERIVED_FLOOR,
    POOL_EXPLICIT_MAX,
    POOL_HEADROOM,
    PoolSizeSource,
    ThreadCapacity,
    ThreadCountSource,
    resolve_pool_size,
)
from hyperdjango.conf import DEFAULTS, clear_settings_cache, resolve_thread_count
from hyperdjango.database import Database, db_offload_worker_count
from hyperdjango.doctor._checks_config import _effective_pool_size
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

# Simulated machines well above the auto floor, tried in order until one makes
# the old doctor formula and the real derivation disagree on THIS host. They
# only ever can agree by coincidence, and the test is about the disagreement.
CANDIDATE_CORES = (64, 65, 96, 97)

# The variables this test owns for the duration: the runner exports a CPU
# budget into every subprocess (which would clamp the simulated machine back to
# the floor), and pool/worker pins would overrule the derivation entirely.
_OWNED_ENV = ("HYPER_CPU_BUDGET", "HYPER_THREAD_POOL_SIZE", "HYPER_POOL_SIZE")


def _threads(resolved: int) -> ThreadCapacity:
    return ThreadCapacity(
        requested=0,
        resolved=resolved,
        source=ThreadCountSource.AUTO,
        cores=resolved,
        budget=resolved,
        reason="test",
    )


@contextlib.contextmanager
def _machine(cores: int, **settings: object) -> Iterator[None]:
    """A machine with ``cores`` usable cores and no inherited capacity env."""
    saved = {k: os.environ.get(k) for k in _OWNED_ENV}
    for k in _OWNED_ENV:
        os.environ.pop(k, None)
    clear_settings_cache()
    try:
        with (
            patch("hyperdjango.capacity.detect_cores", return_value=cores),
            patch.dict(DEFAULTS, settings),
        ):
            yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        clear_settings_cache()


def _old_doctor_formula() -> int:
    """The formula the doctor used to restate, for the disagreement guard."""
    cpu_count = os.cpu_count() or 4
    return min(max(cpu_count * 2, 32), 128)


def _divergent_cores() -> int:
    """A simulated core count where the old formula and the real derivation
    cannot be the same number on this host."""
    old = _old_doctor_formula()
    for cores in CANDIDATE_CORES:
        with _machine(cores):
            derived = _effective_pool_size().resolved
        if derived != old:
            return cores
    return CANDIDATE_CORES[-1]


# ── The equation ─────────────────────────────────────────────────────────────


def test_an_explicit_size_wins_verbatim() -> None:
    cap = resolve_pool_size(_threads(64), 12, 500, 8)
    check("an explicit max_size is honoured", cap.resolved == 12, str(cap))
    check("and says so", cap.source is PoolSizeSource.EXPLICIT, str(cap))
    clamped = resolve_pool_size(_threads(64), POOL_EXPLICIT_MAX + 1, None, 0)
    check(
        "an explicit size above the native maximum is clamped, not dropped",
        clamped.resolved == POOL_EXPLICIT_MAX,
        str(clamped),
    )
    check(
        "and the reason names the clamp",
        str(POOL_EXPLICIT_MAX) in clamped.reason,
        clamped.reason,
    )


def test_the_setting_wins_over_the_derivation() -> None:
    cap = resolve_pool_size(_threads(64), None, 40, 8)
    check("POOL_SIZE is honoured", cap.resolved == 40, str(cap))
    check("and says so", cap.source is PoolSizeSource.SETTING, str(cap))
    check("the reason names POOL_SIZE", "POOL_SIZE" in cap.reason, cap.reason)


def test_the_derivation_leaves_a_connection_for_every_worker() -> None:
    cap = resolve_pool_size(_threads(64), None, 0, 8)
    check(
        "every resolved worker gets a connection, plus headroom and offload",
        cap.resolved == 64 + POOL_HEADROOM + 8,
        str(cap),
    )
    check("and says it derived it", cap.derived, str(cap))
    check(
        "the reason names the worker count it sized against",
        "64 worker" in cap.reason,
        cap.reason,
    )


def test_a_small_machine_is_raised_to_the_floor() -> None:
    cap = resolve_pool_size(_threads(4), None, None, 0)
    check(
        "a tiny worker count still gets the historic floor",
        cap.resolved == POOL_DERIVED_FLOOR,
        str(cap),
    )
    check("and the reason says why", "floor" in cap.reason, cap.reason)


# ── The doctor reports the pool the process has ──────────────────────────────


async def test_the_doctor_number_is_the_running_pools_number() -> None:
    cores = _divergent_cores()
    old = _old_doctor_formula()
    with _machine(cores):
        reported = _effective_pool_size().resolved
        db = Database(isolated_database_url())
        await db.connect()
        try:
            live = int(_db_pool_stats(db._pool_handle)["total"])
        finally:
            await db.disconnect()
    check(
        "the doctor's pool size is the size the live pool was created with",
        reported == live,
        f"doctor={reported} live={live} (simulated {cores} cores)",
    )
    check(
        "and the formula the doctor used to restate is a different number",
        old != live,
        f"old_formula={old} live={live}",
    )


async def test_the_pool_is_sized_for_the_workers_that_will_run() -> None:
    cores = _divergent_cores()
    with _machine(cores):
        workers = resolve_thread_count().resolved
        offload = db_offload_worker_count()
        db = Database(isolated_database_url())
        await db.connect()
        try:
            live = int(_db_pool_stats(db._pool_handle)["total"])
        finally:
            await db.disconnect()
    check(
        "the live pool holds a connection per worker, plus headroom and offload",
        live == workers + POOL_HEADROOM + offload,
        f"live={live} workers={workers} offload={offload}",
    )


async def test_an_explicit_size_reaches_the_live_pool() -> None:
    db = Database(isolated_database_url(), max_size=7)
    await db.connect()
    try:
        live = int(_db_pool_stats(db._pool_handle)["total"])
    finally:
        await db.disconnect()
    check("Database(max_size=7) creates a 7-connection pool", live == 7, str(live))


# ── The native layer no longer has a second equation ─────────────────────────


def test_the_native_layer_refuses_a_size_it_would_have_substituted() -> None:
    url = isolated_database_url()
    for bad in (0, -1, POOL_EXPLICIT_MAX + 1):
        raised = ""
        try:
            handle = _db_configure(url, bad)
        except ValueError as exc:
            raised = str(exc)
        else:
            _db_pool_stats(handle)
            raised = ""
        check(
            f"_db_configure refuses pool_size={bad} instead of auto-tuning it",
            "pool_size must be" in raised,
            raised or "no error raised — a pool was created",
        )


def main() -> bool:
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        if asyncio.iscoroutinefunction(fn):
            asyncio.run(fn())
        else:
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
