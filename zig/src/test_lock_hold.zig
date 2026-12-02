// test_lock_hold.zig — TEST-ONLY: hold a production native lock on the calling
// thread, so a test can prove that a second thread contending for it through
// the real path does not hold up a stop-the-world pause.
//
// Driven by scripts/test_native_lock_waiters_detached.py. The shape of the
// detector: thread A takes the lock here and parks in `_test_lock_release_on`
// (detached, in a poll on a pipe); thread B registers a route / sends a frame
// through the production entry point and blocks on the lock; thread C runs
// `gc.collect()`, which stops the world. C must complete while A still holds
// the lock. A contender that waits ATTACHED is a thread the pause waits for, and
// then every Python thread in the process is parked — the test's own main
// thread too, so it cannot release A. The poll's deadline is the only thing
// that can end that state, which is why A answers WHICH of the two released it:
// the pipe (the test wrote to it after C finished — the pause went through) or
// the deadline (it did not).

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const server = @import("server.zig");
const ws = @import("websocket_server.zig");

/// The lock this thread is holding, and whether it is a WebSocket write mutex
/// (whose connection reference is dropped on release). Written and read only by
/// the thread that holds the lock: `_test_lock_hold` and `_test_lock_release_on`
/// run on the same thread by contract (a pthread mutex is released by its
/// owner).
var held: ?*py.Mutex = null;
var held_ws: bool = false;

/// _test_ws_register(fd) -> int — register a WebSocket connection over `fd` as
/// an accepted upgrade does; 0 when refused. The connection owns `fd` from here
/// and `_ws_release(conn_id)` closes it.
pub fn test_ws_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var fd: c_int = -1;
    if (c.PyArg_ParseTuple(args, "i", &fd) == 0) return null;
    if (fd < 0) {
        py.setValueError("_test_ws_register: fd {d} is not a descriptor", .{fd});
        return null;
    }
    return py.newInt(@intCast(ws.testRegisterConnection(fd)));
}

/// _test_lock_hold(kind, conn_id) -> None — take the named lock on this thread
/// and return holding it. `kind` is "route_registry" (the server's route
/// registry mutex) or "ws_write" (the write mutex of WebSocket connection
/// `conn_id`). Taken with `lockDetaching`: nothing else holds it, so that is one
/// trylock, and it is the way every Python-thread site takes a lock a holder
/// runs Python under.
pub fn test_lock_hold(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var kind_c: [*c]const u8 = null;
    var conn_id: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "sK", &kind_c, &conn_id) == 0) return null;
    if (held != null) {
        py.setError("_test_lock_hold: this thread already holds a lock", .{});
        return null;
    }
    const kind = std.mem.span(kind_c);
    var is_ws = false;
    const m: *py.Mutex = if (std.mem.eql(u8, kind, "route_registry"))
        server.routeRegistryMutexForTest()
    else if (std.mem.eql(u8, kind, "ws_write")) blk: {
        is_ws = true;
        break :blk ws.testWriteMutex(conn_id) orelse {
            py.setValueError("_test_lock_hold: {d} is not a live WebSocket connection", .{conn_id});
            return null;
        };
    } else {
        py.setValueError("_test_lock_hold: unknown lock {s}", .{kind});
        return null;
    };
    m.lockDetaching();
    held = m;
    held_ws = is_ws;
    return py.pyNone();
}

/// _test_lock_release_on(fd, deadline_ms) -> bool — with the thread state
/// released, wait until `fd` is readable or `deadline_ms` passes, then release
/// the lock `_test_lock_hold` took on this thread. True when `fd` released it,
/// False when the deadline did.
pub fn test_lock_release_on(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var fd: c_int = -1;
    var deadline_ms: c_int = 0;
    if (c.PyArg_ParseTuple(args, "ii", &fd, &deadline_ms) == 0) return null;
    const m = held orelse {
        py.setError("_test_lock_release_on: this thread holds no lock", .{});
        return null;
    };
    if (fd < 0 or deadline_ms < 0) {
        py.setValueError("_test_lock_release_on: fd {d}, deadline {d} ms", .{ fd, deadline_ms });
        return null;
    }
    const saved = py.PyEval_SaveThread();
    // bounded: one descriptor, the one argument this call waits on.
    var fds = [1]std.c.pollfd{.{ .fd = fd, .events = std.c.POLL.IN, .revents = 0 }};
    // A failed poll (-1) reads as the deadline: the lock is released either way,
    // and the test is told this file did not release it.
    const ready = std.c.poll(&fds, fds.len, deadline_ms);
    m.unlock();
    if (held_ws) ws.testWriteMutexDone();
    held = null;
    held_ws = false;
    py.PyEval_RestoreThread(saved);
    return if (ready > 0) py.pyTrue() else py.pyFalse();
}
