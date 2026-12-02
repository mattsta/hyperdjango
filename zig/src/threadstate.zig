// threadstate.zig — per-thread state that reads through nothing shared.
//
// Why this exists, measured rather than assumed
// ---------------------------------------------
// Every Python-side answer to "where does per-thread state live" reaches a
// SHARED CONTAINER to find the thread's own entry, and on free-threaded 3.14
// that shared touch is the whole cost. `scripts/bench_per_thread_primitives_
// scaling.py` on this machine: `threading.local` and a `get_ident()`-keyed
// module dict both read a module-level object whose reference count every
// thread contends for, and the curve flattens to a fraction of the machine's
// own control; the identical dict lookup in a table NO other thread reads runs
// at nearly the speed of an attribute load. The container being shared is the
// problem, not the lookup.
//
// A Zig `threadlocal` array is the shape that measurement never had available.
// The thread's own storage is reached from the thread pointer — no Python
// object, no container, no reference count anywhere on the path — and the whole
// operation is one C call from Python.
//
// Threads live for the serve
// --------------------------
// There is no destructor, no reaper, no thread-exit machinery, and none is
// wanted: this platform's worker threads are created at startup and run until
// the process ends. The consequence, stated plainly because it is the one
// thing a caller must know: **a slot's last object stays alive until that
// thread's next `_tls_set` on the same slot, or forever if there is none.**
// What that bounds is `MAX_TLS_OBJECT_SLOTS` objects per live thread — a number
// chosen by program text (slots are allocated by name at import) multiplied by
// a thread count the operator configures. It is not a leak that grows with
// traffic, and a slot holding a per-request object would be a misuse of this
// primitive rather than a reason to add a reaper.
//
// Bounds
// ------
// Both arrays are fixed and both indexes come from Python, which means they
// come from outside this function's control. Every index is cast with
// `bounds.castSize` (which fails on a negative instead of wrapping it into a
// huge `usize`) and checked with `bounds.withinCeiling`, and a refusal is an
// `IndexError` naming the ceiling — never a clamp, because a clamped slot index
// is one thread's state served to another.

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const bounds = @import("bounds.zig");

/// Object slots per thread. Slots are allocated by NAME at import time
/// (`hyperdjango.threadstate.thread_slot`), so this bounds the number of
/// distinct per-thread objects the program text asks for, not anything a
/// request can influence.
pub const MAX_TLS_OBJECT_SLOTS: usize = 64;

/// Boolean flags per thread. Larger than the slot count because a flag is one
/// byte and the natural consumers allocate one PER INSTANCE of something a
/// program may have many of — a re-entrancy guard per log handler, say — rather
/// than one per named concept.
pub const MAX_THREAD_FLAGS: usize = 1024;

// bounded: MAX_TLS_OBJECT_SLOTS — every write and read of this array goes through
// `slotIndex`, which refuses an index at or above the length.
threadlocal var objects: [MAX_TLS_OBJECT_SLOTS]?*c.PyObject = @splat(null);

// bounded: MAX_THREAD_FLAGS — every write and read of this array goes through
// `slotIndex`, which refuses an index at or above the length.
threadlocal var flags: [MAX_THREAD_FLAGS]bool = @splat(false);

/// A Python integer index turned into an array index, or a refusal.
///
/// Split out from the FFI functions because it is the whole safety argument
/// and it is testable without an interpreter. `castSize` is what makes a
/// negative index a refusal rather than a `usize` near 2^64 that then fails a
/// comparison for the wrong reason; `withinCeiling` is what makes "one over"
/// a refusal rather than a read of whatever follows the array.
fn slotIndex(raw: i64, length: usize) bounds.BoundError!usize {
    const idx = try bounds.castSize(usize, raw);
    return bounds.withinCeiling(idx, length - 1);
}

/// Read the index argument, raising the Python error a refusal deserves.
/// Returns null with an exception set; the caller returns null unchanged.
fn readIndex(arg: ?*c.PyObject, length: usize, what: []const u8) ?usize {
    const obj = arg.?;
    if (c.PyLong_Check(obj) == 0) {
        py.setTypeError("{s} index must be an int", .{what});
        return null;
    }
    const raw = c.PyLong_AsLongLong(obj);
    if (raw == -1 and c.PyErr_Occurred() != null) {
        // A value too large for an i64 is not a different KIND of mistake from
        // one merely too large for the array — both name a slot that does not
        // exist — so the caller gets one exception type to handle.
        c.PyErr_Clear();
        py.setIndexError("{s} index out of range: the ceiling is {d}", .{ what, length - 1 });
        return null;
    }
    return slotIndex(raw, length) catch {
        py.setIndexError(
            "{s} index {d} out of range: the ceiling is {d}",
            .{ what, raw, length - 1 },
        );
        return null;
    };
}

/// `_tls_get(slot)` → the object this thread last set in `slot`, or `None`.
///
/// A new reference, like every other read across this FFI: the slot keeps its
/// own. This is THE hot read — one C call, one array index off the thread
/// pointer, one incref of an object only this thread holds.
pub fn tls_get(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const idx = readIndex(arg, MAX_TLS_OBJECT_SLOTS, "thread slot") orelse return null;
    const held = objects[idx] orelse return py.pyNone();
    return py.incref(held);
}

/// `_tls_set(slot, obj)` → `None`. `None` clears the slot.
///
/// The displaced object is released HERE, on the thread that owns it, which is
/// the only thread that may: a slot's contents are never visible to another
/// thread, so no other thread could do it and no lock is needed for this one
/// to. The new value is published BEFORE the old one is released, so a
/// finalizer that runs during that release and reads the same slot sees the
/// new value rather than a pointer that is being freed underneath it.
pub fn tls_set(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var slot_obj: ?*c.PyObject = null;
    var value: ?*c.PyObject = null;
    if (!py.parseArgs(args, "OO", .{ &slot_obj, &value })) return null;
    const idx = readIndex(slot_obj, MAX_TLS_OBJECT_SLOTS, "thread slot") orelse return null;

    const previous = objects[idx];
    const incoming = value.?;
    objects[idx] = if (py.isNone(incoming)) null else py.incref(incoming);
    if (previous) |old| py.decref(old);
    return py.pyNone();
}

/// `_tls_flag_enter(flag)` → whether THIS call took the flag.
///
/// False means this thread already holds it — the re-entrancy answer, and the
/// reason the primitive is a flag rather than a slot holding a bool: taking it
/// and learning whether it was free is one operation, so there is no window
/// between the two for a re-entrant call to slip through.
pub fn tls_flag_enter(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const idx = readIndex(arg, MAX_THREAD_FLAGS, "thread flag") orelse return null;
    if (flags[idx]) return py.pyFalse();
    flags[idx] = true;
    return py.pyTrue();
}

/// `_tls_flag_exit(flag)` → `None`. Releases the flag on this thread.
///
/// Releasing a flag this thread does not hold is not an error: the caller that
/// took it is the caller that releases it, in a `finally`, and making the
/// unheld case raise would turn a guard's cleanup path into a second failure
/// on top of whatever it was cleaning up after.
pub fn tls_flag_exit(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const idx = readIndex(arg, MAX_THREAD_FLAGS, "thread flag") orelse return null;
    flags[idx] = false;
    return py.pyNone();
}

/// `_tls_capacity()` → `(slots, flags)`.
///
/// The Python registry allocates against these rather than repeating the two
/// numbers, so an exhaustion error names the ceiling the arrays actually have
/// and the two halves cannot drift apart.
pub fn tls_capacity(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const slots = py.newInt(@intCast(MAX_TLS_OBJECT_SLOTS)) orelse return null;
    const flag_count = py.newInt(@intCast(MAX_THREAD_FLAGS)) orelse {
        py.decref(slots);
        return null;
    };
    const tuple = c.PyTuple_New(2) orelse {
        py.decref(slots);
        py.decref(flag_count);
        return null;
    };
    // PyTuple_SetItem steals both references.
    _ = c.PyTuple_SetItem(tuple, 0, slots);
    _ = c.PyTuple_SetItem(tuple, 1, flag_count);
    return tuple;
}

// ── Index tests ─────────────────────────────────────────────────────────────
//
// The FFI functions need an interpreter; `slotIndex` does not, and it is where
// every hostile index is decided.

test "slotIndex accepts the whole array and nothing past it" {
    try std.testing.expectEqual(@as(usize, 0), try slotIndex(0, MAX_TLS_OBJECT_SLOTS));
    try std.testing.expectEqual(
        @as(usize, MAX_TLS_OBJECT_SLOTS - 1),
        try slotIndex(@intCast(MAX_TLS_OBJECT_SLOTS - 1), MAX_TLS_OBJECT_SLOTS),
    );
    try std.testing.expectError(
        bounds.BoundError.NoSpace,
        slotIndex(@intCast(MAX_TLS_OBJECT_SLOTS), MAX_TLS_OBJECT_SLOTS),
    );
}

test "slotIndex refuses a negative index instead of wrapping it" {
    // The failure this rules out: `@intCast(usize, -1)` is 2^64-1, which is
    // past the ceiling and would be refused by luck rather than by the check.
    // -1 must be refused BECAUSE it is negative, on every array length.
    try std.testing.expectError(bounds.BoundError.Overflow, slotIndex(-1, MAX_TLS_OBJECT_SLOTS));
    try std.testing.expectError(bounds.BoundError.Overflow, slotIndex(-1, MAX_THREAD_FLAGS));
    try std.testing.expectError(
        bounds.BoundError.Overflow,
        slotIndex(std.math.minInt(i64), MAX_TLS_OBJECT_SLOTS),
    );
}

test "slotIndex refuses the far-out-of-range indexes a caller can spell" {
    for ([_]i64{ 1 << 40, std.math.maxInt(i64) }) |raw| {
        try std.testing.expectError(bounds.BoundError.NoSpace, slotIndex(raw, MAX_TLS_OBJECT_SLOTS));
        try std.testing.expectError(bounds.BoundError.NoSpace, slotIndex(raw, MAX_THREAD_FLAGS));
    }
}

test "the flag array is checked against its own length, not the slot array's" {
    // A single shared ceiling would have made flag 64 unreachable or slot 1023
    // a read past the end; each array is checked against its own length.
    try std.testing.expectEqual(
        @as(usize, MAX_TLS_OBJECT_SLOTS),
        try slotIndex(@intCast(MAX_TLS_OBJECT_SLOTS), MAX_THREAD_FLAGS),
    );
    try std.testing.expectError(
        bounds.BoundError.NoSpace,
        slotIndex(@intCast(MAX_THREAD_FLAGS), MAX_THREAD_FLAGS),
    );
}
