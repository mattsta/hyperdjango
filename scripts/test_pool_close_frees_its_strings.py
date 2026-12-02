"""Closing a native pool frees the strings it was opened with.

What was wrong: ``_db_configure`` parses the connection URL into a target
(``zig/src/dsn.zig``: host, user, password, database and the startup-parameter
map, all in one arena) and handed that target to the pool, whose options point
straight into it. Nothing ever freed it: ``_db_close_pool`` drops the registry's
reference and the pool's last reference runs ``pg.Pool.deinit``, which frees the
pool's own arena and connections but not the caller's target. Every open/close
cycle left the target behind — a process that opens pools per tenant, per test
or per Django connection grew without bound.

The fix makes the pool own what it reads: ``pg.Pool.init`` copies every string
its options reference into the pool's arena, freed exactly when the last
reference runs ``deinit`` (after every checked-out connection is home, so no
thread can still hold one of those pointers), and ``_db_configure`` frees its
parsed target on every exit.

The same bound then caught a second cause: every pool built an OpenSSL
``SSL_CTX`` at init (``prefer`` is the default sslmode) and freed it at close,
and the C heap does not come back flat from that — a bare
``SSL_CTX_new``/``SSL_CTX_free`` loop, with no driver code at all, left the
in-use bytes 60-80 per cycle higher when interleaved with these cycles on a
loaded host (88 per cycle in a full suite run), against 0 with
``sslmode=disable``. The pool now builds its TLS context on demand
(``pg/tls.zig`` ``Source``), by the first connection the server agrees to TLS
for; this database answers the SSLRequest with ``N``, so the cycles below make
no TLS context at all, as libpq would not.

A third, from GSSAPI (``gssencmode=prefer``, the default, as libpq): every
TCP connection first asks whether the process has Kerberos credentials, and
the driver made that library call on a NEW thread each time; the allocator's
per-thread state each new thread claimed showed as ~800-970 bytes per cycle
over the first several hundred cycles, against 0 for ``gssencmode=disable``.
The calls now run on a few library threads that live for the process
(``pg/gss.zig`` ``MAX_WORKERS``), and a "no credentials" answer is reused for
a second. The cycles below run that whole path through the driver's own code
-- the probe queued, made on a library thread, its state released -- with the
stand-in mechanism (``_test_gss_mechanism("fake-no-credentials")``, re-armed
each cycle so every cycle asks afresh). The host's own library is kept out of
the measurement on purpose: macOS's GSS.framework answers through an XPC
channel to its credential daemon and manages that state itself -- one call
swings this process's C heap by up to half a megabyte either way (it shrinks
again when idle), `leaks --atExit` finds nothing of it after 1500 cycles, and
its live objects (``heap --diffFrom``) are libdispatch reconnect records that
stop at ~850 (823 after 600 calls, 849 after 2400) -- the framework's, not the
pool's, and not something closing a pool could free.

What this proves: after a warm-up, ``CYCLES`` open → query → close cycles on a
URL carrying startup parameters leave the C heap's in-use bytes (the native
extension allocates through libc ``malloc``; the free-threaded interpreter's
own objects live in mimalloc segments outside it) within ``MAX_BYTES_PER_CYCLE``
per cycle. The leaked target was the URL's decoded parts plus a hash map of its
startup parameters in an arena — hundreds of bytes per cycle at least — so the
bound separates the two outcomes by construction.

Measurement: one process, one thread, heap in-use bytes read with
``malloc_zone_statistics`` (macOS) or ``mallinfo2`` (glibc) before and after the
cycles; single-connection pools opened one at a time. Peak RSS from the run
JSON: 49 MB (one pool alive at a time).

Run: uv run hyper-test pool_close_frees_its_strings
"""

# hyper-test: db_isolated

from __future__ import annotations

import ctypes
import gc
import sys
from urllib.parse import quote, urlsplit, urlunsplit

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_configure,
    _db_query,
    _test_gss_mechanism,
)

from hyperdjango.conf import fill_url_auth, split_search_path
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

WARMUP_CYCLES = 50
CYCLES = 600
#: Growth the heap may show per cycle without it being the target: allocator
#: bookkeeping and size-class slack. The leaked target is several times this.
MAX_BYTES_PER_CYCLE = 64
CONNECT_TIMEOUT_MS = 10_000

_LIBC = ctypes.CDLL(None)


class _MallocStatistics(ctypes.Structure):
    """``malloc_statistics_t`` from ``<malloc/malloc.h>``."""

    _fields_ = [
        ("blocks_in_use", ctypes.c_uint),
        ("size_in_use", ctypes.c_size_t),
        ("max_size_in_use", ctypes.c_size_t),
        ("size_allocated", ctypes.c_size_t),
    ]


class _MallInfo2(ctypes.Structure):
    """``struct mallinfo2`` from glibc's ``<malloc.h>``."""

    _fields_ = [
        (name, ctypes.c_size_t)
        for name in (
            "arena",
            "ordblks",
            "smblks",
            "hblks",
            "hblkhd",
            "usmblks",
            "fsmblks",
            "uordblks",
            "fordblks",
            "keepcost",
        )
    ]


def heap_in_use() -> int:
    """Bytes the C heap has handed out and not had back."""
    if sys.platform == "darwin":
        stats = _MallocStatistics()
        _LIBC.malloc_zone_statistics(None, ctypes.byref(stats))
        return int(stats.size_in_use)
    _LIBC.mallinfo2.restype = _MallInfo2
    info = _LIBC.mallinfo2()
    return int(info.uordblks + info.hblkhd)


def cycle(url: str) -> None:
    # Re-armed every cycle: the next connection asks the credential question
    # afresh (a "no" is otherwise reused for a second), so each cycle runs the
    # whole GSSAPI probe -- queue, library thread, release -- through the
    # driver's own code.
    _test_gss_mechanism("fake-no-credentials")
    handle = _db_configure(url, 1, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    try:
        _db_query(handle, "SELECT 1", [])
    finally:
        _db_close_pool(handle)


def main() -> int:
    base = fill_url_auth(isolated_database_url())
    schema = split_search_path(base).search_path
    options = quote(f"-csearch_path={schema} -c lock_timeout=4321", safe="")
    url = urlunsplit(
        urlsplit(base)._replace(
            query=f"options={options}&application_name=pool_close_probe"
        )
    )

    for _ in range(WARMUP_CYCLES):
        cycle(url)
    gc.collect()
    before = heap_in_use()
    for _ in range(CYCLES):
        cycle(url)
    gc.collect()
    after = heap_in_use()

    per_cycle = (after - before) / CYCLES
    check(
        f"{CYCLES} open/close cycles leave the C heap flat "
        f"(<= {MAX_BYTES_PER_CYCLE} bytes per cycle)",
        per_cycle <= MAX_BYTES_PER_CYCLE,
        f"grew {after - before} bytes, {per_cycle:.1f} per cycle",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
