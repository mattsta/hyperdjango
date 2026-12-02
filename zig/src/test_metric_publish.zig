// test_metric_publish.zig — TEST-ONLY: race the first use of a lazily
// registered native metric from many threads at once.
//
// Driven by scripts/test_native_metric_first_use.py, in a fresh interpreter so
// the race is on the true first use. `n_threads` native threads meet at a spin
// barrier (released within nanoseconds of each other, far tighter than any
// Python-level barrier) and each makes `per_thread` bumps through the metric's
// real bump path. The metrics are registered on first use; a registration that
// lets a thread past before the counter is published drops that thread's
// bumps, so the scrape then shows fewer than n_threads * per_thread. Each
// family is raced once per process: a second call finds it registered.
//
// The workers run no Python, so the caller lets go of its thread state for the
// spawn and the joins, as test_locks.zig does.

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const db = @import("db.zig");
const ws = @import("websocket_server.zig");
const server = @import("server.zig");

const MAX_THREADS = 256;

const Family = enum { decode, catalog, listener, ws_frame, ws_admission, server };

const Race = struct {
    family: Family,
    /// How many threads the barrier waits for; lowered if a spawn fails, so
    /// the threads already waiting are released and can be joined.
    needed: std.atomic.Value(usize),
    per_thread: u64,
    arrived: std.atomic.Value(usize) = std.atomic.Value(usize).init(0),
};

fn bump(family: Family) void {
    switch (family) {
        .decode => db.noteDecodeFailure(),
        .catalog => db.noteCatalogFailure(),
        .listener => db.noteListenerError(),
        .ws_frame => ws.noteFrameRejected(),
        .ws_admission => ws.noteAdmissionRejected(),
        .server => server.testWorkerResponses(1),
    }
}

fn worker(race: *Race) void {
    _ = race.arrived.fetchAdd(1, .acq_rel);
    while (race.arrived.load(.acquire) < race.needed.load(.acquire)) std.atomic.spinLoopHint();
    if (race.family == .server) {
        server.testWorkerResponses(race.per_thread);
        return;
    }
    var i: u64 = 0;
    while (i < race.per_thread) : (i += 1) bump(race.family);
}

/// _test_metric_first_use(family: str, n_threads: int, per_thread: int) -> None
pub fn test_metric_first_use(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var family_ptr: [*c]const u8 = null;
    var n_threads: c_long = 0;
    var per_thread: c_long = 0;
    if (c.PyArg_ParseTuple(args, "sll", &family_ptr, &n_threads, &per_thread) == 0) return null;
    const family = std.meta.stringToEnum(Family, std.mem.sliceTo(family_ptr, 0)) orelse {
        c.PyErr_SetString(c.PyExc_ValueError, "family is one of decode, catalog, listener, ws_frame, ws_admission, server");
        return null;
    };
    if (n_threads < 1 or n_threads > MAX_THREADS or per_thread < 0) {
        c.PyErr_SetString(c.PyExc_ValueError, "n_threads in 1..256, per_thread >= 0");
        return null;
    }
    // checked: both were range-checked just above.
    const wanted: usize = @intCast(n_threads);
    var race: Race = .{ .family = family, .needed = std.atomic.Value(usize).init(wanted), .per_thread = @intCast(per_thread) };

    // bounded: MAX_THREADS handles; n_threads is refused above MAX_THREADS.
    var threads: [MAX_THREADS]std.Thread = undefined;
    var spawned: usize = 0;
    const save = py.PyEval_SaveThread();
    while (spawned < wanted) : (spawned += 1) {
        threads[spawned] = std.Thread.spawn(.{}, worker, .{&race}) catch break;
    }
    // Release the ones already parked at the barrier so they can be joined.
    if (spawned != wanted) race.needed.store(spawned, .release);
    for (threads[0..spawned]) |th| th.join();
    py.PyEval_RestoreThread(save);

    if (spawned != wanted) {
        c.PyErr_SetString(c.PyExc_RuntimeError, "test racer: thread spawn failed");
        return null;
    }
    return py.pyNone();
}
