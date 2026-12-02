"""One answer to "how many worker threads is this process running".

Two numbers used to answer it. ``THREAD_POOL_SIZE`` is what the operator asked
for and defaults to 24; the native server, handed no explicit value, sizes its
pool from the machine's usable capacity instead. On any machine bigger than
the auto floor those disagree, and ten of the eleven Python callers read the
static 24: the connection-pool default, the WebSocket admission cap, the shard
arrays, the generated systemd units, the WebSocket fallback executor, the span
ring sizing, and three doctor checks.

One of those is ``check_pool_size_vs_thread_count``, which exists to catch the
pg.zig pool/thread deadlock — a pool smaller than the worker count means the
excess workers block forever in ``pool.acquire`` with no wakeup path. On a
64-core host with ``HYPER_POOL_SIZE=40`` it reported "Pool size 40 is adequate
for thread_pool_size 24" while 24 workers would hang. The one diagnostic for
the platform's known deadlock could not see the deadlock.

``conf.resolve_thread_count()`` is now the single authority: it makes the
native server's decision once, returns it with its reasons attached, and the
settings->native bridge starts the server with exactly that number.

This test simulates a machine bigger than the auto floor (the resolution is
pure given a core count, so the core count is the only thing stubbed) and
asserts that every consumer answers the RESOLVED count, not the requested one
— and in particular that the pool/thread check FAILs on the box that has the
deadlock. Reverting any consumer to ``get_setting("THREAD_POOL_SIZE")`` fails
the check about that consumer; reverting the doctor check turns its FAIL back
into the PASS that hid the deadlock.

# hyper-test: unit
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from hyperdjango.app import _export_native_config, resolve_ws_max_connections
from hyperdjango.capacity import (
    WORKER_AUTO_CEILING,
    WORKER_AUTO_MIN,
    WORKER_HARD_MAX,
    ThreadCountSource,
)
from hyperdjango.conf import (
    DEFAULTS,
    clear_settings_cache,
    resolve_shard_count,
    resolve_thread_count,
)
from hyperdjango.database import resolve_pool_capacity
from hyperdjango.doctor._checks_config import (
    check_fd_limit,
    check_pool_size_vs_thread_count,
)
from hyperdjango.doctor._checks_perf import check_thread_pool_config
from hyperdjango.doctor._registry import CheckStatus, DoctorContext
from hyperdjango.services_systemd import no_database_gate
from hyperdjango.systemd import render_app_unit
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.websocket import _make_ws_recv_executor

# A core count no auto-sizer on this machine could arrive at by accident and
# well above the auto floor, so "the consumer answered 24" and "the consumer
# answered the resolved count" can never be the same number.
BIG_MACHINE_CORES = 64
# Above the auto floor's reach and below the hard maximum.
PINNED_ABOVE_CEILING = WORKER_AUTO_CEILING + 64
# Below the auto floor: an explicit small pin must be honoured verbatim, since
# the floor exists to stop auto-sizing DOWN, not to overrule the operator.
PINNED_BELOW_FLOOR = 8

# The variables this test owns for the duration: the runner exports a CPU
# budget into every subprocess (which would clamp the simulated machine back
# to the floor), and the bridge writes the worker count.
_OWNED_ENV = ("HYPER_CPU_BUDGET", "HYPER_THREAD_POOL_SIZE")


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


def _doctor_ctx() -> DoctorContext:
    return DoctorContext(database_url="")


def _one(results: list[object]) -> object:
    return results[0]


# ── The authority itself ─────────────────────────────────────────────────────


def test_the_authority_reports_the_native_decision_and_its_reason() -> None:
    with _machine(BIG_MACHINE_CORES):
        cap = resolve_thread_count()
    check(
        "an unpinned big machine resolves to its core count",
        cap.resolved == BIG_MACHINE_CORES,
        str(cap),
    )
    check(
        "and reports what the operator asked for separately",
        cap.requested == DEFAULTS["THREAD_POOL_SIZE"],
        str(cap),
    )
    check("source says auto", cap.source is ThreadCountSource.AUTO, str(cap))
    check(
        "the reason names the machine", str(BIG_MACHINE_CORES) in cap.reason, cap.reason
    )


def test_a_small_machine_is_raised_to_the_floor() -> None:
    with _machine(4):
        cap = resolve_thread_count()
    check(
        "a 4-core machine still gets the historic floor",
        cap.resolved == WORKER_AUTO_MIN,
        str(cap),
    )
    check("and says so", "floor" in cap.reason, cap.reason)


def test_a_huge_machine_is_capped_at_the_auto_ceiling() -> None:
    with _machine(WORKER_AUTO_CEILING * 4):
        cap = resolve_thread_count()
    check(
        "auto never exceeds the auto ceiling",
        cap.resolved == WORKER_AUTO_CEILING,
        str(cap),
    )
    check("and says so", "ceiling" in cap.reason, cap.reason)


def test_an_explicit_pin_below_the_floor_is_honoured_verbatim() -> None:
    with _machine(BIG_MACHINE_CORES, THREAD_POOL_SIZE=PINNED_BELOW_FLOOR):
        cap = resolve_thread_count()
    check(
        "a pin below the auto floor is not raised to it",
        cap.resolved == PINNED_BELOW_FLOOR,
        str(cap),
    )
    check("source says pinned", cap.source is ThreadCountSource.PINNED, str(cap))


def test_an_explicit_pin_above_the_auto_ceiling_is_honoured_verbatim() -> None:
    with _machine(4, THREAD_POOL_SIZE=PINNED_ABOVE_CEILING):
        cap = resolve_thread_count()
    check(
        "a pin above the auto ceiling is not capped to it",
        cap.resolved == PINNED_ABOVE_CEILING,
        str(cap),
    )


def test_a_fat_finger_pin_is_clamped_at_the_hard_maximum() -> None:
    with _machine(4, THREAD_POOL_SIZE=WORKER_HARD_MAX * 10):
        cap = resolve_thread_count()
    check("clamped to the hard maximum", cap.resolved == WORKER_HARD_MAX, str(cap))
    check("and says so", "hard maximum" in cap.reason, cap.reason)


# ── Every consumer answers the resolved number ───────────────────────────────


def test_the_bridge_starts_the_native_server_with_the_resolved_count() -> None:
    with _machine(BIG_MACHINE_CORES):
        _export_native_config()
        exported = os.environ.get("HYPER_THREAD_POOL_SIZE")
    check(
        "the settings->native bridge publishes the resolved worker count",
        exported == str(BIG_MACHINE_CORES),
        f"exported={exported!r}",
    )


def test_the_connection_pool_is_sized_for_the_workers_that_will_run() -> None:
    with _machine(BIG_MACHINE_CORES, POOL_SIZE=0):
        pool = resolve_pool_capacity().resolved
    check(
        "the default pool leaves a connection for every resolved worker",
        pool > BIG_MACHINE_CORES,
        f"pool={pool} workers={BIG_MACHINE_CORES}",
    )


def test_the_websocket_admission_cap_leaves_the_resolved_workers_room() -> None:
    with _machine(
        BIG_MACHINE_CORES,
        WEBSOCKET_CONCURRENCY="thread",
        WEBSOCKET_MAX_CONNECTIONS=None,
        WEBSOCKET_HTTP_WORKER_RESERVE=4,
    ):
        cap = resolve_ws_max_connections()
    check(
        "the cap is the resolved workers minus the HTTP reserve",
        cap == BIG_MACHINE_CORES - 4,
        f"cap={cap}",
    )


def test_the_shard_arrays_are_striped_for_the_resolved_workers() -> None:
    with _machine(BIG_MACHINE_CORES, SHARD_COUNT=0):
        big = resolve_shard_count()
    with _machine(4, SHARD_COUNT=0):
        small = resolve_shard_count()
    check(
        "a machine that runs more workers gets more shards",
        big > small,
        f"big={big} small={small}",
    )


def test_the_websocket_fallback_executor_tracks_the_resolved_workers() -> None:
    with _machine(BIG_MACHINE_CORES):
        executor = _make_ws_recv_executor()
    try:
        check(
            "the fallback recv executor is sized from the resolved count",
            executor._max_workers == BIG_MACHINE_CORES,
            f"max_workers={executor._max_workers}",
        )
    finally:
        executor.shutdown(wait=False)


def _pin_lines() -> list[str]:
    """The worker-pin lines of an app unit rendered on this (mocked) host."""
    unit = render_app_unit(
        service_name="hyperdjango-pin",
        app="app:app",
        host="127.0.0.1",
        port=8000,
        run_as="deploy",
        workdir=Path("/srv/pin"),
        env_path=Path("/etc/hyperdjango/hyperdjango-pin.env"),
        python="/usr/bin/python3",
        postgres=no_database_gate("test"),
        thread_capacity=resolve_thread_count(),
    )
    return [ln for ln in unit.splitlines() if "HYPER_THREAD_POOL_SIZE" in ln]


def test_the_generated_unit_pins_only_what_the_operator_pinned() -> None:
    with _machine(BIG_MACHINE_CORES):
        auto_lines = _pin_lines()
    with _machine(BIG_MACHINE_CORES, THREAD_POOL_SIZE=PINNED_BELOW_FLOOR):
        pinned_lines = _pin_lines()
    check(
        "an auto-sized deployment carries no worker pin into the unit",
        auto_lines == [],
        repr(auto_lines),
    )
    check(
        "a pinned deployment carries exactly its pin",
        pinned_lines == [f'Environment="HYPER_THREAD_POOL_SIZE={PINNED_BELOW_FLOOR}"'],
        repr(pinned_lines),
    )


# ── The deadlock diagnostic ──────────────────────────────────────────────────


def test_the_pool_thread_check_fails_on_the_box_that_has_the_deadlock() -> None:
    """A pool above the requested count and below the resolved one.

    This is exactly the configuration the check was written for: 64 workers
    will start, 40 connections exist, and 24 of those workers will block in
    pool.acquire forever. Read against THREAD_POOL_SIZE the check called it
    adequate.
    """
    with _machine(BIG_MACHINE_CORES, POOL_SIZE=BIG_MACHINE_CORES - 24):
        result = _one(check_pool_size_vs_thread_count(_doctor_ctx()))
    check(
        "a pool below the resolved worker count is a FAIL",
        result.status is CheckStatus.FAIL,
        f"{result.status} — {result.message}",
    )
    check(
        "and the message names the worker count that will actually run",
        str(BIG_MACHINE_CORES) in result.message,
        result.message,
    )


def test_the_pool_thread_check_still_passes_a_correctly_sized_pool() -> None:
    with _machine(BIG_MACHINE_CORES, POOL_SIZE=BIG_MACHINE_CORES + 16):
        result = _one(check_pool_size_vs_thread_count(_doctor_ctx()))
    check(
        "a pool with headroom above the resolved count passes",
        result.status is CheckStatus.PASS,
        f"{result.status} — {result.message}",
    )


def test_the_fd_limit_expectation_counts_the_workers_that_will_run() -> None:
    with _machine(BIG_MACHINE_CORES, POOL_SIZE=100, LISTEN_BACKLOG=4096):
        big = _one(check_fd_limit(_doctor_ctx()))
    with _machine(4, POOL_SIZE=100, LISTEN_BACKLOG=4096):
        small = _one(check_fd_limit(_doctor_ctx()))
    needed = [
        int(m.group(1))
        for m in (re.search(r"~(\d+)", r.message) for r in (big, small))
        if m
    ]
    check(
        "the fd expectation read both machines",
        len(needed) == 2,
        f"{big.message!r} / {small.message!r}",
    )
    if len(needed) == 2:
        check(
            "the bigger machine needs more fds by exactly its extra workers",
            needed[0] - needed[1] == BIG_MACHINE_CORES - WORKER_AUTO_MIN,
            f"{needed[0]} - {needed[1]}",
        )


def test_the_perf_check_reports_the_running_thread_count() -> None:
    with _machine(BIG_MACHINE_CORES):
        result = _one(check_thread_pool_config(_doctor_ctx()))
    check(
        "the perf check reports the resolved thread count",
        f"{BIG_MACHINE_CORES} threads" in result.message,
        result.message,
    )
    check(
        "and explains where the number came from",
        str(BIG_MACHINE_CORES) in result.detail,
        result.detail,
    )


def main() -> bool:
    print("── the authority ──")
    test_the_authority_reports_the_native_decision_and_its_reason()
    test_a_small_machine_is_raised_to_the_floor()
    test_a_huge_machine_is_capped_at_the_auto_ceiling()
    test_an_explicit_pin_below_the_floor_is_honoured_verbatim()
    test_an_explicit_pin_above_the_auto_ceiling_is_honoured_verbatim()
    test_a_fat_finger_pin_is_clamped_at_the_hard_maximum()
    print("\n── every consumer ──")
    test_the_bridge_starts_the_native_server_with_the_resolved_count()
    test_the_connection_pool_is_sized_for_the_workers_that_will_run()
    test_the_websocket_admission_cap_leaves_the_resolved_workers_room()
    test_the_shard_arrays_are_striped_for_the_resolved_workers()
    test_the_websocket_fallback_executor_tracks_the_resolved_workers()
    test_the_generated_unit_pins_only_what_the_operator_pinned()
    print("\n── the deadlock diagnostic ──")
    test_the_pool_thread_check_fails_on_the_box_that_has_the_deadlock()
    test_the_pool_thread_check_still_passes_a_correctly_sized_pool()
    test_the_fd_limit_expectation_counts_the_workers_that_will_run()
    test_the_perf_check_reports_the_running_thread_count()
    return finish()


if __name__ == "__main__":
    run_main(main)
