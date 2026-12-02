// H3 geospatial primitives — a minimal Python surface over the H3 v4 C library.
//
// The H3 source (the mattsta/h3 fork, github.com/mattsta/h3, v4.7.0) is compiled
// into this same native extension by build.zig, with per-ISA SIMD kernels
// selected for the target CPU (NEON on aarch64, AVX2/AVX-512 on x86_64; see
// `addH3`). `@cImport("h3api.h")` sees the v4 API directly because `H3_EXPORT`
// resolves to unprefixed symbols (h3api.h.in:38).
//
// Surface (mirrors the `_db_*` block in main.zig; registered in `methods`):
//   _h3_lat_lng_to_cell(lat_deg, lng_deg, res) -> int          write-path + viewer cell
//   _h3_grid_disk(origin_cell, k)             -> list[int]      the radius recall fan-out
//   _h3_grid_disk_distances(origin_cell, k)   -> list[(cell,d)] adaptive ring-expansion
//   _h3_grid_distance(a, b)                   -> int | None     diagnostics
//   _h3_cell_to_parent(cell, parent_res)      -> int            the shard key
//   _h3_get_resolution(cell)                  -> int            validation
//   _h3_edge_to_vertexes(edge)                -> (int, int)     a directed edge's two vertexes
//   _h3_gosper_boundary_edges(cell, child_res) -> list[int]     a cell's outline at child_res
//
// HONESTY / SAFETY discipline (ADR-0026, S3-RECALL-GEO-DESIGN §2.2):
//   * Every wrapper checks `H3Error != E_SUCCESS` and RAISES ValueError (or
//     returns None where None is a meaningful "no answer", e.g. gridDistance
//     across a pentagon) — it NEVER fabricates a cell index. This is the same
//     discipline as `coarse_distance_meters` returning None on a missing bucket.
//   * uint64 -> int64 BIGINT GUARD: H3Index is uint64; Postgres BIGINT is int64.
//     A valid H3 cell has bit 63 (the reserved high bit) = 0, so it fits a
//     positive int64. `cellToI64` checks bit 63 and raises if set, so a
//     malformed value can never silently wrap negative in the h3_cell column.
//   * Python ints arriving as the uint64 cell are read back through the same
//     guard (`i64ToCell`) so a negative / out-of-range int is rejected, never
//     reinterpreted.

const std = @import("std");
const bounds = @import("bounds.zig");
const py = @import("py.zig");
const c = py.c;

// ── H3 v4 C API (compiled into this ext; symbols are unprefixed) ─────────────
// Declared here rather than via @cImport("h3api.h") on the whole module so the
// rest of the codebase is unaffected; the symbols resolve at link time against
// the compiled H3 object files. Signatures verified against
// priv/h3/include/h3api.h (generated from upstream h3api.h.in; priv/h3/README.md).

const LatLng = extern struct {
    lat: f64, // latitude in radians
    lng: f64, // longitude in radians
};

const H3Index = u64;
const H3Error = u32;
const E_SUCCESS: H3Error = 0;

extern fn latLngToCell(g: *const LatLng, res: c_int, out: *H3Index) H3Error;
extern fn maxGridDiskSize(k: c_int, out: *i64) H3Error;
extern fn gridDisk(origin: H3Index, k: c_int, out: [*]H3Index) H3Error;
extern fn gridDiskDistances(origin: H3Index, k: c_int, out: [*]H3Index, distances: [*]c_int) H3Error;
extern fn gridDistance(origin: H3Index, h3: H3Index, distance: *i64) H3Error;
extern fn cellToParent(h: H3Index, parentRes: c_int, parent: *H3Index) H3Error;
extern fn getResolution(h: H3Index) c_int;
extern fn degsToRads(degrees: f64) f64;
extern fn isValidCell(h: H3Index) c_int;
extern fn edgeToVertexes(edge: H3Index, v1: *H3Index, v2: *H3Index) H3Error;

// The Gosper island boundary edge iterator (priv/h3/include/iterators.h). Not
// in h3api.h: upstream exports it (DECLSPEC) but documents it as internal, with
// NO input validation — `iterInitGosper` trusts a valid cell and
// `res(cell) <= childRes <= MAX_H3_RES`, so `h3_gosper_boundary_edges` checks
// all three before calling it. The struct is returned by value, so its layout
// must be iterators.h's exactly; the comptime assertion below holds it.
const MAX_H3_RES = 15; // constants.h
const IterEdgesGosper = extern struct {
    e: H3Index, // current directed edge; 0 (H3_NULL) once exhausted
    remaining: i64, // edges left to yield, including the current one
    _edgePos: i8,
    _walkPos: [MAX_H3_RES + 1]i8,
    _parentRes: i8,
    _childRes: i8,
    _isPentagon: bool,
};
comptime {
    // u64 + i64 + i8 + i8[16] + i8 + i8 + bool = 36 bytes, padded to the
    // struct's 8-byte alignment: what a C compiler lays out for iterators.h.
    std.debug.assert(@sizeOf(IterEdgesGosper) == 40);
    std.debug.assert(@offsetOf(IterEdgesGosper, "_walkPos") == 17);
    std.debug.assert(@offsetOf(IterEdgesGosper, "_isPentagon") == 35);
}
extern fn iterInitGosper(h: H3Index, childRes: c_int) IterEdgesGosper;
extern fn iterStepGosper(iter: *IterEdgesGosper) void;

/// The most directed edges one `_h3_gosper_boundary_edges` call returns —
/// exactly a hexagon's outline ten resolutions below it (6 · 3^10). A cell's
/// outline at `child_res` has 6 · 3^(child_res − res) edges (5 · … for a
/// pentagon), so a res-0 cell outlined at res 15 is 86 million of them; the
/// count is the caller's to choose through two small integers, and this is the
/// number above which the answer is a refusal rather than a list that size.
/// Published to Python as `H3_GOSPER_MAX_EDGES`.
pub const MAX_GOSPER_EDGES: usize = 354_294; // 6 · 3^10

/// The largest `k` `_h3_grid_disk` / `_h3_grid_disk_distances` answer. A disk
/// of radius k is up to 3k(k+1)+1 cells (H3's `maxGridDiskSize`), and both
/// entry points allocate that many slots BEFORE H3 fills them, so k is the
/// caller's lever on memory: k = 10^4 is 3·10^8 cells, gigabytes, from one
/// small integer. The ceiling is chosen from what a disk is FOR — it is the
/// right-hand side of one indexed `cell IN (...)` lookup (docs/geo.md), and a
/// request-built IN is capped at `REQUEST_MAX_IN_LIST`, whose largest
/// configurable value is 100,000. 182 is the largest k whose disk fits that
/// (99,919 cells); k = 183 is 101,017. The docs' widest radius is k = 5.
/// Published to Python as `H3_GRID_DISK_MAX_K`.
pub const MAX_GRID_DISK_K: usize = 182;

/// The cells a disk at `MAX_GRID_DISK_K` holds: 3 · 182 · 183 + 1. The most
/// slots either grid-disk entry point ever allocates. Published to Python as
/// `H3_GRID_DISK_MAX_CELLS`.
pub const MAX_GRID_DISK_CELLS: usize = 99_919;

/// The cells a disk of radius `k` can hold — H3's `maxGridDiskSize` formula.
fn gridDiskCells(k: usize) usize {
    return 3 * k * (k + 1) + 1;
}

comptime {
    // The two published numbers are one fact, and the ceiling is the LARGEST k
    // that fits the request-built IN maximum (conf.py REQUEST_MAX_IN_LIST
    // max_value, 100,000): the next k does not.
    std.debug.assert(gridDiskCells(MAX_GRID_DISK_K) == MAX_GRID_DISK_CELLS);
    std.debug.assert(MAX_GRID_DISK_CELLS <= 100_000);
    std.debug.assert(gridDiskCells(MAX_GRID_DISK_K + 1) > 100_000);
}

/// The slot count for a grid disk of radius `k`, or null with ValueError set.
/// `k` is refused outside 0..MAX_GRID_DISK_K BEFORE anything is allocated or
/// handed to H3, naming the entry point that was called; H3's own count is
/// then held to `MAX_GRID_DISK_CELLS` so a library that disagreed with the
/// formula is a refusal, not a larger allocation.
fn gridDiskSlots(name: []const u8, k: c_long) ?usize {
    if (k < 0 or k > MAX_GRID_DISK_K) {
        py.setValueError(
            "{s} k must be 0..{d} (got {d}): a disk past k {d} is more than the {d} cells one call returns",
            .{ name, MAX_GRID_DISK_K, k, MAX_GRID_DISK_K, MAX_GRID_DISK_CELLS },
        );
        return null;
    }
    var max_size: i64 = 0;
    // bounded: k is 0..MAX_GRID_DISK_K (182) by the branch above, far inside a C int.
    if (maxGridDiskSize(@intCast(k), &max_size) != E_SUCCESS or max_size <= 0) {
        py.setValueError("{s}: maxGridDiskSize failed for k {d}", .{ name, k });
        return null;
    }
    const n = bounds.castSize(usize, max_size) catch {
        py.setValueError("{s}: H3 reported {d} cells for k {d}", .{ name, max_size, k });
        return null;
    };
    return bounds.withinCeiling(n, MAX_GRID_DISK_CELLS) catch {
        py.setValueError(
            "{s}: H3 sized a k {d} disk at {d} cells, past the {d} one call returns",
            .{ name, k, n, MAX_GRID_DISK_CELLS },
        );
        return null;
    };
}

// ── uint64 <-> int64 BIGINT boundary guards (risk #1) ────────────────────────

/// Convert an H3 cell (uint64) to a Python int via i64, guarding bit 63.
/// A valid H3 index reserves bit 63 = 0; if it is set the value is malformed
/// and we raise rather than let it wrap negative in a BIGINT column.
fn cellToPyInt(cell: H3Index) ?*c.PyObject {
    if ((cell >> 63) & 1 == 1) {
        py.setValueError("H3 cell index has reserved bit 63 set (0x{x}) — refusing to wrap negative in BIGINT", .{cell});
        return null;
    }
    // bounded: the branch above refuses any cell with bit 63 set, so this is at
    // most 2^63-1 — exactly what a long long holds.
    return c.PyLong_FromLongLong(@intCast(cell));
}

/// Read a Python int back into an H3 cell (uint64), guarding the int64 range.
/// Rejects negatives (a stored BIGINT can never be a valid cell with bit 63
/// set) and any value PyLong_AsLongLong cannot represent.
fn pyIntToCell(obj: ?*c.PyObject) ?H3Index {
    const v: i64 = c.PyLong_AsLongLong(obj);
    if (v == -1 and c.PyErr_Occurred() != null) {
        // The OverflowError/TypeError is already set by CPython.
        return null;
    }
    if (v < 0) {
        py.setValueError("H3 cell index must be a non-negative BIGINT (got {d})", .{v});
        return null;
    }
    // bounded: the two branches above return for an overflow and for a negative,
    // so v is 0..2^63-1 and widening it into a u64 is exact.
    return @intCast(v);
}

/// Validate an H3 resolution argument (0..15) before passing it to C, so a
/// bad res raises a clean ValueError instead of an opaque E_RES_DOMAIN.
fn validRes(res: c_long) bool {
    if (res < 0 or res > 15) {
        py.setValueError("H3 resolution must be in 0..15 (got {d})", .{res});
        return false;
    }
    return true;
}

// ── Python-facing wrappers ───────────────────────────────────────────────────

/// _h3_lat_lng_to_cell(lat_deg, lng_deg, res) -> int
/// Latitude/longitude are accepted in DEGREES (the coarse bucket center) and
/// converted to radians via degsToRads before latLngToCell. Raises ValueError
/// on any H3Error (e.g. NaN coords) — NEVER returns a fabricated cell.
pub fn h3_lat_lng_to_cell(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var lat_deg: f64 = undefined;
    var lng_deg: f64 = undefined;
    var res: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "ddl", &lat_deg, &lng_deg, &res) == 0) return null;
    if (!validRes(res)) return null;

    const g = LatLng{ .lat = degsToRads(lat_deg), .lng = degsToRads(lng_deg) };
    var cell: H3Index = 0;
    const err = latLngToCell(&g, @intCast(res), &cell);
    if (err != E_SUCCESS) {
        py.setValueError("latLngToCell failed (H3Error {d}) for ({d}, {d}) res {d}", .{ err, lat_deg, lng_deg, res });
        return null;
    }
    return cellToPyInt(cell);
}

/// _h3_grid_disk(origin_cell, k) -> list[int]
/// All cells within grid distance k of origin (the recall fan-out). Raises
/// ValueError on a k outside 0..MAX_GRID_DISK_K (before anything is allocated)
/// or any H3Error; returns a Python list of cell ints (E_SUCCESS guarantees no
/// fabricated members — H3 zero-fills empties).
pub fn h3_grid_disk(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var origin_obj: ?*c.PyObject = null;
    var k: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "Ol", &origin_obj, &k) == 0) return null;
    const origin = pyIntToCell(origin_obj) orelse return null;
    const n = gridDiskSlots("grid_disk", k) orelse return null;

    const out = std.heap.c_allocator.alloc(H3Index, n) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer std.heap.c_allocator.free(out);
    @memset(out, 0);

    // bounded: gridDiskSlots refused k outside 0..MAX_GRID_DISK_K (182), inside a C int.
    const err = gridDisk(origin, @intCast(k), out.ptr);
    if (err != E_SUCCESS) {
        py.setValueError("gridDisk failed (H3Error {d}) for cell 0x{x} k {d}", .{ err, origin, k });
        return null;
    }

    const list = c.PyList_New(0) orelse return null;
    for (out) |cell| {
        if (cell == 0) continue; // gridDisk zero-fills slots that fall off pentagons
        const py_cell = cellToPyInt(cell) orelse {
            c.Py_DecRef(list);
            return null;
        };
        if (c.PyList_Append(list, py_cell) != 0) {
            c.Py_DecRef(py_cell);
            c.Py_DecRef(list);
            return null;
        }
        c.Py_DecRef(py_cell);
    }
    return list;
}

/// _h3_grid_disk_distances(origin_cell, k) -> list[(cell, distance)]
/// Like grid_disk but each survivor is paired with its ring distance from
/// origin — the substrate for adaptive ring-expansion (sparse-cell recall).
/// The same k ceiling, refused the same way before anything is allocated.
pub fn h3_grid_disk_distances(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var origin_obj: ?*c.PyObject = null;
    var k: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "Ol", &origin_obj, &k) == 0) return null;
    const origin = pyIntToCell(origin_obj) orelse return null;
    const n = gridDiskSlots("grid_disk_distances", k) orelse return null;

    const cells = std.heap.c_allocator.alloc(H3Index, n) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer std.heap.c_allocator.free(cells);
    const dists = std.heap.c_allocator.alloc(c_int, n) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer std.heap.c_allocator.free(dists);
    @memset(cells, 0);
    @memset(dists, 0);

    // bounded: gridDiskSlots refused k outside 0..MAX_GRID_DISK_K (182), inside a C int.
    const err = gridDiskDistances(origin, @intCast(k), cells.ptr, dists.ptr);
    if (err != E_SUCCESS) {
        py.setValueError("gridDiskDistances failed (H3Error {d}) for cell 0x{x} k {d}", .{ err, origin, k });
        return null;
    }

    const list = c.PyList_New(0) orelse return null;
    for (cells, dists) |cell, dist| {
        if (cell == 0) continue;
        const py_cell = cellToPyInt(cell) orelse {
            c.Py_DecRef(list);
            return null;
        };
        const py_dist = c.PyLong_FromLong(@intCast(dist)) orelse {
            c.Py_DecRef(py_cell);
            c.Py_DecRef(list);
            return null;
        };
        // PyTuple_Pack steals nothing; it INCREFs, so we own our refs still.
        const tup = c.PyTuple_Pack(2, py_cell, py_dist) orelse {
            c.Py_DecRef(py_cell);
            c.Py_DecRef(py_dist);
            c.Py_DecRef(list);
            return null;
        };
        c.Py_DecRef(py_cell);
        c.Py_DecRef(py_dist);
        if (c.PyList_Append(list, tup) != 0) {
            c.Py_DecRef(tup);
            c.Py_DecRef(list);
            return null;
        }
        c.Py_DecRef(tup);
    }
    return list;
}

/// _h3_grid_distance(a, b) -> int | None
/// Grid distance between two cells. Returns None (NOT a raise) on E_FAILED /
/// pentagon / resolution-mismatch — an honest "no answer", never a fabricated
/// number. This is diagnostics only; recall does not depend on it.
pub fn h3_grid_distance(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var a_obj: ?*c.PyObject = null;
    var b_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OO", &a_obj, &b_obj) == 0) return null;
    const a = pyIntToCell(a_obj) orelse return null;
    const b = pyIntToCell(b_obj) orelse return null;

    var dist: i64 = 0;
    const err = gridDistance(a, b, &dist);
    if (err != E_SUCCESS) {
        // No clean integer distance exists (different res / pentagon span).
        return py.pyNone();
    }
    return c.PyLong_FromLongLong(dist);
}

/// _h3_cell_to_parent(cell, parent_res) -> int
/// The coarser parent cell (the shard key at RES_SHARD). Raises ValueError on
/// any H3Error (e.g. parent_res finer than the cell's own resolution).
pub fn h3_cell_to_parent(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var cell_obj: ?*c.PyObject = null;
    var parent_res: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "Ol", &cell_obj, &parent_res) == 0) return null;
    const cell = pyIntToCell(cell_obj) orelse return null;
    if (!validRes(parent_res)) return null;

    var parent: H3Index = 0;
    const err = cellToParent(cell, @intCast(parent_res), &parent);
    if (err != E_SUCCESS) {
        py.setValueError("cellToParent failed (H3Error {d}) for cell 0x{x} parent_res {d}", .{ err, cell, parent_res });
        return null;
    }
    return cellToPyInt(parent);
}

/// _h3_get_resolution(cell) -> int
/// The resolution (0..15) of a cell. Used to validate stored cells. H3's
/// getResolution returns an int directly (no H3Error); a value outside 0..15
/// indicates a malformed cell and raises.
pub fn h3_get_resolution(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var cell_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &cell_obj) == 0) return null;
    const cell = pyIntToCell(cell_obj) orelse return null;

    const res = getResolution(cell);
    if (res < 0 or res > 15) {
        py.setValueError("getResolution returned {d} for cell 0x{x} — malformed cell", .{ res, cell });
        return null;
    }
    return c.PyLong_FromLong(@intCast(res));
}

/// _h3_edge_to_vertexes(edge) -> (int, int)
/// The start and end vertexes of a directed edge, as H3 vertex indexes, in the
/// right-hand-rule order H3 defines: the start is the origin cell's vertex in
/// the edge's direction, the end the next one counter-clockwise. Raises
/// ValueError on any H3Error — a cell, a vertex, an edge with an invalid
/// direction or a pentagon's deleted K edge is E_DIR_EDGE_INVALID.
pub fn h3_edge_to_vertexes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var edge_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &edge_obj) == 0) return null;
    const edge = pyIntToCell(edge_obj) orelse return null;

    var start: H3Index = 0;
    var end: H3Index = 0;
    const err = edgeToVertexes(edge, &start, &end);
    if (err != E_SUCCESS) {
        py.setValueError("edgeToVertexes failed (H3Error {d}) for edge 0x{x}", .{ err, edge });
        return null;
    }
    const py_start = cellToPyInt(start) orelse return null;
    const py_end = cellToPyInt(end) orelse {
        c.Py_DecRef(py_start);
        return null;
    };
    const tup = c.PyTuple_New(2) orelse {
        c.Py_DecRef(py_start);
        c.Py_DecRef(py_end);
        return null;
    };
    // PyTuple_SetItem STEALS both references — no decref of py_start/py_end after.
    _ = c.PyTuple_SetItem(tup, 0, py_start);
    _ = c.PyTuple_SetItem(tup, 1, py_end);
    return tup;
}

/// _h3_gosper_boundary_edges(cell, child_res) -> list[int]
/// The directed edges outlining `cell`'s children at `child_res` (its "Gosper
/// island"): every edge's origin is a descendant of `cell` and its destination
/// is not, and the edges form one closed loop in counter-clockwise order. The
/// loop's starting edge is not specified — any rotation is the same outline.
/// A hexagon has 6 · 3^(child_res − res) of them, a pentagon 5 · 3^(…);
/// `child_res == res` gives the cell's own edges.
///
/// `iterInitGosper` validates nothing, so the cell, `child_res` (0..15) and
/// `child_res >= res(cell)` are all checked here first, and the edge count —
/// H3's own, the iterator's `remaining` — is refused above
/// `MAX_GOSPER_EDGES` BEFORE the list is allocated.
pub fn h3_gosper_boundary_edges(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var cell_obj: ?*c.PyObject = null;
    var child_res: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "Ol", &cell_obj, &child_res) == 0) return null;
    const cell = pyIntToCell(cell_obj) orelse return null;
    if (isValidCell(cell) == 0) {
        py.setValueError("gosper_boundary_edges: 0x{x} is not a valid H3 cell", .{cell});
        return null;
    }
    if (!validRes(child_res)) return null;
    const res = getResolution(cell);
    if (child_res < res) {
        py.setValueError("gosper_boundary_edges: child_res {d} is coarser than the cell's resolution {d}", .{ child_res, res });
        return null;
    }

    // bounded: validRes holds child_res to 0..15 above.
    var iter = iterInitGosper(cell, @intCast(child_res));
    const count = bounds.castSize(usize, iter.remaining) catch {
        py.setValueError("gosper_boundary_edges: H3 reported {d} edges for cell 0x{x} at res {d}", .{ iter.remaining, cell, child_res });
        return null;
    };
    _ = bounds.withinCeiling(count, MAX_GOSPER_EDGES) catch {
        py.setValueError(
            "gosper_boundary_edges: cell 0x{x} outlined at res {d} is {d} edges, past the {d} one call returns",
            .{ cell, child_res, count, MAX_GOSPER_EDGES },
        );
        return null;
    };

    const list = py.newList(count) orelse return null;
    var i: usize = 0;
    while (iter.e != 0) : (iterStepGosper(&iter)) {
        if (i == count) {
            // The iterator yielded more edges than it said it would: refuse
            // rather than write past the list it sized.
            c.Py_DecRef(list);
            py.setValueError("gosper_boundary_edges: H3 yielded more than its {d} edges for cell 0x{x}", .{ count, cell });
            return null;
        }
        const py_edge = cellToPyInt(iter.e) orelse {
            c.Py_DecRef(list);
            return null;
        };
        // PyList_SetItem STEALS py_edge.
        // bounded: i < count ≤ MAX_GOSPER_EDGES, within Py_ssize_t.
        _ = c.PyList_SetItem(list, @intCast(i), py_edge);
        i += 1;
    }
    if (i != count) {
        c.Py_DecRef(list);
        py.setValueError("gosper_boundary_edges: H3 yielded {d} of its {d} edges for cell 0x{x}", .{ i, count, cell });
        return null;
    }
    return list;
}
