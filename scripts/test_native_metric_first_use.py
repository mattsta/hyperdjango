#!/usr/bin/env python3
# hyper-test: unit
"""A lazily registered native metric counts every bump, even the ones made while
it is being registered — and no native global is published by a plain store.

What was wrong. The native counters that register on first use — the driver's
decode and catalogue failures (``zig/src/db.zig``), the LISTEN mux's errors,
reconnects and connected gauge, the WebSocket rejected-frame and admission
counters (``zig/src/websocket_server.zig``) and the server's response series
(``zig/src/server.zig`` ``initServerMetrics``) — claimed a flag by
compare-and-swap and let every thread that LOST the swap return at once. The
winner was still allocating and registering; a loser went on to read the
counter's pointer, found it null and dropped its bump. In the driver's
listener and the WebSocket module the winner also stored the pointer with a
plain write that other threads read plainly — a data race as well as a lost
count. The first failures a process ever sees, and every worker's first
responses when a server starts, are exactly the ones that race.

The fix. Registration runs under a ``metrics.Once`` (``zig/src/metrics_py.zig``):
a caller returns only when the registration is finished, the pointers are
published with release stores before ``done`` is, and every reader takes them
with an acquire load — one load per bump, as before. The span ring's pointer
(``zig/src/metrics/span_ring.zig``), which ``_span_is_operational`` and
``_span_capacity`` read plainly from any thread while ``init`` wrote it
plainly under its lock, is published and read the same way; and the Django
catch-all handler (``zig/src/server.zig``) is published atomically and refused
while the server runs, where replacing it dropped the reference to a handler a
worker could be calling.

What this proves. In a fresh interpreter per round (so the race is on the true
first use), ``_test_metric_first_use`` releases native threads together from a
spin barrier and each makes its bumps through the family's real bump path; the
Prometheus exposition then shows the family's series registered exactly once
and holding exactly threads × bumps. The subprocess inherits
``HYPER_NATIVE_BUILD``, so ``hyper-test --build=debug`` races the Debug build.
And the shape is refused going forward: a scan of every native source finds no
flag claimed by compare-and-swap whose losers return with nothing done, and no
plain store to a module-level optional pointer outside the module-exec slot
except the sites named in ``SINGLE_THREADED`` with the reason each is
single-threaded by construction. The scanner is run over small sources written
here first, so a clean answer is its verdict and not its blindness.
The scan lives in ``scripts/_lazy_publish_scan.py``;
``tests/test_native_lazy_publish.py`` holds it as a gate.

Measured peak RSS: 110 MB (run JSON peak_rss_mb, Debug build).

Run: uv run hyper-test native_metric_first_use
     uv run hyper-test native_metric_first_use --build=debug
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango import _hyperdjango_native as native
from hyperdjango.testkit import check, finish, run_main

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _lazy_publish_scan import (  # noqa: E402
    allowlisted_sites_exist,
    scan_all,
    scan_source,
)

ROOT = Path(__file__).resolve().parent.parent
THREADS = 32
BUMPS = 200
ROUNDS = 3


@dataclass(frozen=True, slots=True)
class Family:
    """One lazily registered metric family: the series a bump lands in, and
    every series its registration publishes (each must appear exactly once)."""

    name: str
    counted: str
    registers: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()


FAMILIES: tuple[Family, ...] = (
    Family(
        "decode",
        "hyperdjango_native_decode_failures_total",
        ("hyperdjango_native_decode_failures_total",),
    ),
    Family(
        "catalog",
        "hyperdjango_native_catalog_lookup_failures_total",
        ("hyperdjango_native_catalog_lookup_failures_total",),
    ),
    Family(
        "listener",
        "hyperdjango_db_listen_errors_total",
        (
            "hyperdjango_db_listener_reconnects_total",
            "hyperdjango_db_listen_errors_total",
            "hyperdjango_db_listener_connected",
        ),
    ),
    Family(
        "ws_frame",
        "hyperdjango_ws_frames_rejected_total",
        (
            "hyperdjango_ws_frames_rejected_total",
            "hyperdjango_ws_admission_rejected_total",
        ),
    ),
    Family(
        "ws_admission",
        "hyperdjango_ws_admission_rejected_total",
        (
            "hyperdjango_ws_frames_rejected_total",
            "hyperdjango_ws_admission_rejected_total",
        ),
    ),
    Family(
        "server",
        "hyperdjango_native_responses_total",
        (
            "hyperdjango_native_responses_total",
            "hyperdjango_native_static_responses_total",
            "hyperdjango_native_connections_active",
            "hyperdjango_native_response_degraded_total",
        ),
        (("HYPER_TELEMETRY_ENABLED", "1"),),
    ),
)


# ── The race, in a fresh interpreter ─────────────────────────────────────────


def _race_child(family_name: str) -> int:
    """Race the family's first use, then print its series as one JSON line."""
    family = next(f for f in FAMILIES if f.name == family_name)
    native._test_metric_first_use(family.name, THREADS, BUMPS)
    body = native._metric_registry_write_prometheus().decode()
    types = {
        name: sum(1 for line in body.splitlines() if line.startswith(f"# TYPE {name} "))
        for name in family.registers
    }
    value = None
    for line in body.splitlines():
        if line.startswith(family.counted + " "):
            value = int(float(line.split(" ", 1)[1]))
    print(json.dumps({"value": value, "types": types}))
    return 0


def _race(family: Family) -> None:
    print(f"\n── first use of {family.name}, {THREADS} threads at once ──")
    env = os.environ.copy()
    env.update(dict(family.env))
    for round_no in range(ROUNDS):
        proc = subprocess.run(
            [sys.executable, __file__, "--race", family.name],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
            cwd=ROOT,
        )
        lines = proc.stdout.strip().splitlines()
        try:
            got = json.loads(lines[-1]) if lines else {}
        except ValueError:
            got = {}
        check(
            f"{family.name} round {round_no}: {family.counted} holds every one of "
            f"{THREADS}×{BUMPS} bumps",
            proc.returncode == 0 and got.get("value") == THREADS * BUMPS,
            f"rc={proc.returncode} got={got!r} err={proc.stderr[-600:]!r}",
        )
        check(
            f"{family.name} round {round_no}: every series it registers is registered once",
            got.get("types") == dict.fromkeys(family.registers, 1),
            f"types={got.get('types')!r}",
        )


# ── The shape, refused in every native source ───────────────────────────────


_SYNTHETIC_BAD = """
var flag: std.atomic.Value(u8) = std.atomic.Value(u8).init(0);
var counter: ?*metrics.DynCounter = null;
fn init() void {
    if (@cmpxchgStrong(u8, &flag.raw, 0, 1, .acquire, .monotonic) != null) return;
    counter = metrics.registerCounter("x", "y");
}
var ready = std.atomic.Value(bool).init(false);
fn init2() void {
    if (ready.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) {
        return;
    }
}
"""

_SYNTHETIC_GOOD = """
var counter: ?*metrics.DynCounter = null;
var ring: ?[*]Slot = null;
fn init() void {
    @atomicStore(?*metrics.DynCounter, &counter, metrics.registerCounter("x", "y"), .release);
}
fn exec() c_int {
    // module-exec: called only from the module-exec slot.
    ring = alloc();
    return 0;
}
fn zone(idx: usize) ?*c.PyObject {
    if (claims[idx].cmpxchgStrong(false, true, .acq_rel, .acquire) != null) {
        return build();
    }
    return null;
}
test "plain stores in a unit test are one thread" {
    counter = null;
}
"""


def _scanner_sees_the_shapes() -> None:
    print("\n── the scanner reports each shape it refuses ──")
    bad = scan_source("synthetic_bad.zig", _SYNTHETIC_BAD)
    check(
        "a flag claimed with 0→1 or false→true whose losers return is reported, twice",
        [s.shape for s in bad].count("claim-then-return") == 2,
        bad,
    )
    check(
        "a plain store of an optional-pointer global is reported",
        [s.shape for s in bad].count("plain-publish") == 1,
        bad,
    )
    good = scan_source("synthetic_good.zig", _SYNTHETIC_GOOD)
    check(
        "release stores, module-exec stores, a loser that builds its own value and test blocks pass",
        good == [],
        good,
    )


def _no_lazy_publish() -> None:
    print("\n── no native global is published by a plain store or a bare claim ──")
    sites = scan_all()
    check(
        "every native source is free of claim-then-return and unproven plain publishes",
        sites == [],
        "\n".join(f"{s.path}:{s.line} [{s.shape}] {s.text}" for s in sites),
    )
    stale = allowlisted_sites_exist()
    check(
        "every single-threaded allowlist entry still names a real store",
        stale == [],
        stale,
    )


def main() -> bool:
    for family in FAMILIES:
        _race(family)
    _scanner_sees_the_shapes()
    _no_lazy_publish()
    return finish()


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--race":
        sys.exit(_race_child(sys.argv[2]))
    run_main(main)
