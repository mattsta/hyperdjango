// watermark.zig — process-wide high-water marks that every thread reads for free.
//
// Why this exists
// ---------------
// A reader that keeps its OWN per-thread copy of something another process
// changes (the order book's board, the spot price board) rechecks on an
// interval. Each thread's interval runs on its own clock, so after one thread
// has rechecked and served the new state, a sibling still inside its window
// serves the OLD one: two requests from one client, one after the other, read
// a book whose sequence went backwards. What closes that is one number per
// process — the highest counter value any thread has observed — that a reader
// compares its own against before answering from its copy.
//
// On free-threaded 3.14 that number cannot be a Python object: every thread
// reading a shared int contends for its reference count (scaling rule 1), and
// pinning each new value immortal leaks one int per change for a counter that
// moves many times a second. Here a mark is a cell in a fixed native array: a
// raise is one atomic fetch-max, a read is one acquire load that hands back a
// fresh int only the calling thread holds. Nothing shared is touched in Python.
//
// Cells
// -----
// Allocated at runtime, rarely — one per (watch, database) a process reads —
// by `_watermark_alloc`, which refuses past `MAX_WATERMARKS` rather than
// recycling: a recycled cell would hand one database's mark to another. Cells
// live for the process (no free), which is what the allocation count bounds.
//
// Bounds
// ------
// Every cell index comes from Python and goes through `bounds.castSize` and
// `bounds.withinCeiling` against the number ALLOCATED, not the array length: an
// index never handed out names no mark, and reading it would answer 0 for a
// mark that does not exist.

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const bounds = @import("bounds.zig");

/// Cells in the process. One per (watch, database) a process reads — program
/// text times the databases an operator configures, never anything a request
/// can influence.
pub const MAX_WATERMARKS: usize = 4096;

// bounded: MAX_WATERMARKS — every access goes through `cellIndex`, which
// refuses an index at or above the allocated count (itself ≤ the length).
var cells: [MAX_WATERMARKS]std.atomic.Value(i64) = @splat(std.atomic.Value(i64).init(0));

/// Cells handed out so far; only ever grows, never past `MAX_WATERMARKS`.
var allocated: std.atomic.Value(usize) = std.atomic.Value(usize).init(0);

/// Take the next cell, or `null` when every cell is in use. A CAS loop rather
/// than a fetch-add so a refused allocation does not push the count past the
/// ceiling (and so past the array) for the calls that follow.
fn allocCell() ?usize {
    var current = allocated.load(.acquire);
    while (current < MAX_WATERMARKS) {
        if (allocated.cmpxchgWeak(current, current + 1, .acq_rel, .acquire)) |seen| {
            current = seen;
        } else {
            return current;
        }
    }
    return null;
}

/// A Python integer index turned into a cell index, or a refusal — split out
/// because it is the whole safety argument and testable without Python.
fn cellIndex(raw: i64, handed_out: usize) bounds.BoundError!usize {
    const idx = try bounds.castSize(usize, raw);
    if (handed_out == 0) return bounds.BoundError.NoSpace;
    return bounds.withinCeiling(idx, handed_out - 1);
}

fn readCell(arg: ?*c.PyObject) ?usize {
    const obj = arg.?;
    if (c.PyLong_Check(obj) == 0) {
        py.setTypeError("watermark cell must be an int", .{});
        return null;
    }
    const handed_out = allocated.load(.acquire);
    const raw = c.PyLong_AsLongLong(obj);
    if (raw == -1 and c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        py.setIndexError("watermark cell out of range: {d} allocated", .{handed_out});
        return null;
    }
    return cellIndex(raw, handed_out) catch {
        py.setIndexError("watermark cell {d} was never allocated: {d} allocated", .{ raw, handed_out });
        return null;
    };
}

/// `_watermark_alloc()` → a new cell's index; its mark starts at 0.
pub fn watermark_alloc(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const idx = allocCell() orelse {
        py.setError("every watermark cell is in use: the ceiling is {d}", .{MAX_WATERMARKS});
        return null;
    };
    return py.newInt(@intCast(idx));
}

/// `_watermark_raise(cell, value)` → the mark after the raise (forward only:
/// a value below the mark leaves it).
pub fn watermark_raise(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var cell_obj: ?*c.PyObject = null;
    var value: c_longlong = 0;
    if (!py.parseArgs(args, "OL", .{ &cell_obj, &value })) return null;
    const idx = readCell(cell_obj) orelse return null;
    const incoming: i64 = @intCast(value);
    const before = cells[idx].fetchMax(incoming, .acq_rel);
    return py.newInt(@max(before, incoming));
}

/// `_watermark_read(cell)` → the mark. The hot read: one acquire load.
pub fn watermark_read(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const idx = readCell(arg) orelse return null;
    return py.newInt(cells[idx].load(.acquire));
}

// ── Tests ───────────────────────────────────────────────────────────────────

test "cellIndex accepts only cells handed out" {
    try std.testing.expectEqual(@as(usize, 0), try cellIndex(0, 1));
    try std.testing.expectEqual(@as(usize, 2), try cellIndex(2, 3));
    try std.testing.expectError(bounds.BoundError.NoSpace, cellIndex(3, 3));
    try std.testing.expectError(bounds.BoundError.NoSpace, cellIndex(0, 0));
}

test "cellIndex refuses a negative index instead of wrapping it" {
    try std.testing.expectError(bounds.BoundError.Overflow, cellIndex(-1, MAX_WATERMARKS));
    try std.testing.expectError(bounds.BoundError.Overflow, cellIndex(std.math.minInt(i64), MAX_WATERMARKS));
}

test "cellIndex refuses one over the whole array" {
    try std.testing.expectError(
        bounds.BoundError.NoSpace,
        cellIndex(@intCast(MAX_WATERMARKS), MAX_WATERMARKS),
    );
    try std.testing.expectError(bounds.BoundError.NoSpace, cellIndex(std.math.maxInt(i64), MAX_WATERMARKS));
}

test "a raise is forward only" {
    var cell = std.atomic.Value(i64).init(0);
    _ = cell.fetchMax(7, .acq_rel);
    _ = cell.fetchMax(3, .acq_rel);
    try std.testing.expectEqual(@as(i64, 7), cell.load(.acquire));
}
