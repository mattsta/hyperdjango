// WhereNode Zig acceleration — native fast-path for compiled query cache.
//
// _where_cache_key: Single FFI call computes 64-bit FNV-1a hash from
//   filter/exclude lists directly. Iterates Python tuples in-place —
//   no intermediate list allocation needed on the Python side.
//
//   Takes: (filters: list[(key,value)], excludes: list[(key,value)])
//   Returns: int (64-bit structural hash)
//
//   Extracts key strings and value shapes (None=0, True=1, False=2,
//   empty_collection=3, plain_non_empty=4, some_null=5, all_null=6)
//   natively, matching where.value_shape().
//
//   ⚠ LOCKSTEP INVARIANT: valueShape() below and where.value_shape() (Python)
//   MUST return identical shape codes for every value. They feed two halves of
//   the SAME compiled-SQL cache: the native FNV hash (plain filters) and the
//   Python Q-object structural key. The __in lookup emits three DIFFERENT SQL
//   templates with different bind-param counts depending on null content
//   ([1,2]→`= ANY($1)`; [1,None]→`(= ANY($1) OR IS NULL)`; [None]→`IS NULL`),
//   so codes 4/5/6 keep those three variants in distinct cache buckets. Change
//   one function ⇒ change the other.

const std = @import("std");
pub const py = @import("py.zig");
const pynames = @import("names.zig");
const c = py.c;

// FNV-1a constants
const FNV_OFFSET: u64 = 0xcbf29ce484222325;
const FNV_PRIME: u64 = 0x100000001b3;

inline fn fnv_byte(h: u64, b: u8) u64 {
    return (h ^ b) *% FNV_PRIME;
}

fn fnv_bytes(h: u64, data: []const u8) u64 {
    var hash = h;
    for (data) |b| hash = fnv_byte(hash, b);
    return hash;
}

fn fnv_u64(h: u64, val: u64) u64 {
    var hash = h;
    // bounded: exactly the eight bytes a u64 occupies; @bitCast cannot produce any other size.
    const bytes: [8]u8 = @bitCast(val);
    for (bytes) |b| hash = fnv_byte(hash, b);
    return hash;
}

/// Map a None count over a non-empty collection to a null-aware shape code:
/// 0 nones → 4 (plain), all nones → 6, otherwise → 5. `n` is the collection
/// length (> 0).
inline fn nullShape(none_count: usize, n: usize) u64 {
    if (none_count == 0) return 4;
    if (none_count == n) return 6;
    return 5;
}

/// Compute value shape matching where.value_shape() — MUST stay in lockstep
/// (see LOCKSTEP INVARIANT at top of file):
///   None=0, True=1, False=2, empty_collection=3,
///   non-empty no-null=4, non-empty some-null=5, non-empty all-null=6
fn valueShape(obj: *c.PyObject) u64 {
    const none_ptr = @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct));
    if (obj == none_ptr)
        return 0;
    if (obj == @as(*c.PyObject, @ptrCast(&c._Py_TrueStruct)))
        return 1;
    if (obj == @as(*c.PyObject, @ptrCast(&c._Py_FalseStruct)))
        return 2;
    if (c.PyList_Check(obj) != 0) {
        const size = c.PyList_Size(obj);
        if (size <= 0) return 3;
        // bounded: the line above returns for size <= 0, so this is a positive
        // Py_ssize_t, which a usize holds on every target this builds for.
        const n: usize = @intCast(size);
        var none_count: usize = 0;
        for (0..n) |i| {
            // checked: the loop index is below the list length read from the same object, which is
            // already a Py_ssize_t.
            // immutable: a filter value, materialized once into the QuerySet's own list at
            // `filter()` entry and never written after; only the item's identity is compared.
            const item = c.PyList_GetItem(obj, @intCast(i)); // borrowed
            if (item != null and item.? == none_ptr) none_count += 1;
        }
        return nullShape(none_count, n);
    }
    if (c.PyTuple_Check(obj) != 0) {
        const size = c.PyTuple_Size(obj);
        if (size <= 0) return 3;
        // bounded: the line above returns for size <= 0, so this is a positive
        // Py_ssize_t, which a usize holds on every target this builds for.
        const n: usize = @intCast(size);
        var none_count: usize = 0;
        for (0..n) |i| {
            // checked: the loop index is below the tuple length read from the same object, which is
            // already a Py_ssize_t.
            const item = c.PyTuple_GetItem(obj, @intCast(i)); // borrowed
            if (item != null and item.? == none_ptr) none_count += 1;
        }
        return nullShape(none_count, n);
    }
    // set / frozenset — reachable from the native path when a filter uses a set
    // value, e.g. `.filter(id__in={1, 2})`. A set holds None at most once, so
    // "contains None" + size fully determines the null-aware shape.
    if (c.PyAnySet_Check(obj)) {
        const size = c.PySet_Size(obj);
        if (size <= 0) return 3;
        const has_none = c.PySet_Contains(obj, none_ptr) == 1;
        if (!has_none) return 4;
        if (size == 1) return 6;
        return 5;
    }
    return 4;
}

/// Hash a list of (key, value) filter tuples.
/// Extracts key string + value shape from each tuple item.
fn hashFilterList(start_hash: u64, filter_list: *c.PyObject) u64 {
    var hash = start_hash;
    // PyList_Size returns -1 (and sets an exception) for a non-list; guard the
    // signed→usize cast so a negative length can't become a huge loop bound.
    const size = c.PyList_Size(filter_list);
    if (size < 0) {
        c.PyErr_Clear();
        return hash;
    }
    // checked: the branch four lines above returns for a negative size.
    const n: usize = @intCast(size);

    for (0..n) |i| {
        // checked: the loop index is below the list length read from the same object, which is
        // already a Py_ssize_t.
        // immutable: a QuerySet's `_filters` / `_excludes` are copy-on-write — every
        // chainable builds a new list (`filter()` → `_clone(filters=new_filters)`), so a
        // published list is never written; the body runs no Python.
        const item = c.PyList_GetItem(filter_list, @intCast(i)) orelse {
            c.PyErr_Clear();
            continue;
        };
        // Each item is a (key, value) tuple
        const key_obj = c.PyTuple_GetItem(item, 0); // borrowed
        const val_obj = c.PyTuple_GetItem(item, 1); // borrowed
        if (key_obj == null or val_obj == null) {
            c.PyErr_Clear();
            continue;
        }

        // Hash key string
        var key_len: c.Py_ssize_t = 0;
        const key_ptr = c.PyUnicode_AsUTF8AndSize(key_obj, &key_len);
        if (key_ptr != null) {
            hash = fnv_bytes(hash, @as([*]const u8, @ptrCast(key_ptr))[0..@intCast(key_len)]);
        } else {
            // Non-UTF8/surrogate key — clear so the stale exception can't leak.
            c.PyErr_Clear();
        }

        // Hash value shape
        hash = fnv_u64(hash, valueShape(val_obj.?));
    }

    return hash;
}

// ---------------------------------------------------------------------------
// _where_cache_key(filters, excludes) → int
// ---------------------------------------------------------------------------

// ---------------------------------------------------------------------------
// _where_compile(node, start_idx) → (sql, params, next_idx)
// ---------------------------------------------------------------------------

// The five node attributes are read by their interned, pinned names from the
// one registry (`names.zig`), interned at module exec before any compile can
// run. They were once interned by the first compile under a native mutex held
// across `PyUnicode_InternFromString`, which can stop at a safe point for a
// stop-the-world pause with a second compiling thread blocked on the mutex
// while attached; module exec has no second thread to race.

// ---------------------------------------------------------------------------
// SQL assembly buffers
//
// The clause is assembled into growable buffers, NOT a fixed stack array. A
// fixed array forces a choice between two wrong behaviours the moment a tree's
// SQL outgrows it: drop the overflow — silently emitting a WHERE with FEWER
// conditions than the caller wrote, which for a tenant or permission predicate
// means returning rows the caller excluded — or reject a query the Python
// semantics accept. There is no size at which either is acceptable, so there is
// no size limit: the buffers grow to whatever the tree needs, and the only
// remaining failure is a real allocation failure, reported as MemoryError.
//
// The buffers are retained per thread, so the steady state still performs zero
// allocator work: a warm thread reuses the capacity its earlier compiles grew.
// Capacity above the retention cap is released instead of pinned for the life
// of the thread, so one pathological query cannot hold that memory forever.
// ---------------------------------------------------------------------------

const assembly_allocator = std.heap.c_allocator;

/// Half-open `[start, end)` byte range of one child's SQL inside the assembly
/// buffer. compileBranch records one per non-empty child, then splices the
/// connectors between those fragments in a second pass.
const Fragment = struct { start: usize, end: usize };

/// Capacity a thread keeps between calls. Real WHERE clauses are a few hundred
/// bytes, so this is never reached in normal operation and every compile after
/// the first allocates nothing; a one-off huge tree sheds its oversized buffer
/// on the way out.
const SQL_BUF_RETAIN_CAP: usize = 64 * 1024;

/// Same discipline for the child-fragment stack, counted in entries.
const FRAGMENT_RETAIN_CAP: usize = 1024;

/// Recursion ceiling for the tree walk. Frames are small (there is no per-level
/// scratch array any more), but the walk is still recursive and worker threads
/// can be configured down to a 256 KB stack, so cap the depth and raise
/// RecursionError rather than overflow the stack. Real WHERE trees from the ORM
/// nest single digits deep.
const MAX_COMPILE_DEPTH: u32 = 512;

/// One thread's assembly state. Grouped into a single `threadlocal` so a
/// compile resolves the thread-local address ONCE instead of once per buffer
/// per touch — on this platform that resolution is a real call, not a register
/// read, and the compile path is short enough for it to show up.
const ThreadBuffers = struct {
    sql: std.ArrayList(u8) = .empty,
    scratch: std.ArrayList(u8) = .empty,
    fragments: std.ArrayList(Fragment) = .empty,

    /// Re-entrancy guard. `PyObject_GetAttr` on the node runs arbitrary Python
    /// for any type with `__getattr__`, and that can call back into
    /// `_where_compile` on this same thread; the nested call must not scribble
    /// on the outer call's half-built clause, so it works in private buffers.
    busy: bool = false,
};

threadlocal var _thread_buffers: ThreadBuffers = .{};

/// Everything the tree walk writes into. Threaded through the recursion so the
/// fragment stack is shared by every level instead of one array per level.
const Assembly = struct {
    sql: *std.ArrayList(u8),
    scratch: *std.ArrayList(u8),
    fragments: *std.ArrayList(Fragment),
    params: *c.PyObject,
};

/// Clear a per-thread buffer for reuse, releasing capacity that grew past
/// `retain_cap` instead of pinning it for the life of the thread.
fn resetRetained(
    comptime T: type,
    list: *std.ArrayList(T),
    gpa: std.mem.Allocator,
    retain_cap: usize,
) void {
    if (list.capacity > retain_cap) {
        list.clearAndFree(gpa);
    } else {
        list.clearRetainingCapacity();
    }
}

/// Render `$<idx>` into `out`. Total: a u32 is at most 10 decimal digits, so
/// '$' + digits always fits the 12-byte buffer and there is no failure path.
fn formatPlaceholder(out: *[12]u8, idx: u32) []const u8 {
    out[0] = '$';
    var digits: [10]u8 = undefined;
    var n = idx;
    var d: usize = 0;
    while (true) {
        digits[d] = '0' + @as(u8, @intCast(n % 10));
        d += 1;
        n /= 10;
        if (n == 0) break;
    }
    var i: usize = 0;
    while (i < d) : (i += 1) out[1 + i] = digits[d - 1 - i];
    return out[0 .. 1 + d];
}

/// Append a leaf template to `sql`, replacing each `{}` with `$N` starting at
/// `start_idx`. Returns the next free parameter index. Pure — no CPython.
///
/// Literal text between placeholders is copied a RUN at a time, not a byte at a
/// time: a per-byte loop re-checks capacity once per character and costs more
/// than everything else in the call on a typical `"col" = {}` leaf.
fn renderTemplate(
    gpa: std.mem.Allocator,
    sql: *std.ArrayList(u8),
    template: []const u8,
    start_idx: u32,
    negated: bool,
) std.mem.Allocator.Error!u32 {
    // One growth check covers the whole leaf in the common case: the literal
    // text plus the `NOT (…)` wrapper. A placeholder that renders wider than the
    // `{}` it replaces grows the buffer again, which the appends below handle.
    try sql.ensureUnusedCapacity(gpa, template.len + 6);

    var idx = start_idx;
    if (negated) sql.appendSliceAssumeCapacity("NOT (");

    var run_start: usize = 0;
    var pos: usize = 0;
    while (pos + 1 < template.len) {
        if (template[pos] == '{' and template[pos + 1] == '}') {
            try sql.appendSlice(gpa, template[run_start..pos]);
            var num_buf: [12]u8 = undefined;
            try sql.appendSlice(gpa, formatPlaceholder(&num_buf, idx));
            idx += 1;
            pos += 2;
            run_start = pos;
        } else {
            pos += 1;
        }
    }
    try sql.appendSlice(gpa, template[run_start..]);

    if (negated) try sql.append(gpa, ')');
    return idx;
}

/// Splice `parts` — already sitting in `sql`, back to back — into one clause:
/// connectors between fragments, parentheses around a multi-part OR, `NOT (…)`
/// around the whole when negated. The result can be longer than the region the
/// fragments occupy, so it is built in `scratch` and copied back over them.
/// Pure — no CPython.
fn joinFragments(
    gpa: std.mem.Allocator,
    sql: *std.ArrayList(u8),
    scratch: *std.ArrayList(u8),
    parts: []const Fragment,
    is_or: bool,
    negated: bool,
) std.mem.Allocator.Error!void {
    if (parts.len == 0) return;

    // A lone un-negated child needs no connectors and no parentheses, so the
    // fragment already in `sql` IS the finished clause — the copy out and back
    // would reproduce it byte for byte. Single-child branches are the common
    // shape (every mixin-injected guard wraps one condition), so skip it.
    if (parts.len == 1 and !negated) return;

    scratch.clearRetainingCapacity();
    // Reserve for the whole clause up front. The fragments sit back to back, so
    // their combined length is the span from the first start to the last end;
    // add room for the connectors and the wrapping parentheses. A hint only —
    // the appends still grow the buffer if it is short.
    try scratch.ensureUnusedCapacity(
        gpa,
        (parts[parts.len - 1].end -| parts[0].start) + parts.len * 5 + 8,
    );
    if (negated) try scratch.appendSlice(gpa, "NOT (");
    if (is_or and parts.len > 1) try scratch.append(gpa, '(');

    for (parts, 0..) |part, i| {
        if (i > 0) try scratch.appendSlice(gpa, if (is_or) " OR " else " AND ");
        try scratch.appendSlice(gpa, sql.items[part.start..part.end]);
    }

    if (is_or and parts.len > 1) try scratch.append(gpa, ')');
    if (negated) try scratch.append(gpa, ')');

    const write_start = parts[0].start;
    try sql.resize(gpa, write_start + scratch.items.len);
    @memcpy(sql.items[write_start..][0..scratch.items.len], scratch.items);
}

/// Compile a WhereNode tree to (sql_string, params_list, next_idx).
/// Native acceleration of WhereNode.compile() — single-pass split/join
/// into per-thread growable buffers.
pub fn where_compile(_: ?*c.PyObject, args: [*]?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (nargs != 2) {
        py.setError("_where_compile requires 2 args (node, start_idx)", .{});
        return null;
    }
    // checked: args is a vectorcall argument array and nargs was tested for exactly 2 four
    // lines above, so both indices are present. (The scanner reads the subscript as a fixed-
    // size array declaration; it is an index into the caller's array, bounded by that test.)
    const node = args[0] orelse return null;
    // checked: the same nargs == 2 test five lines above covers this index.
    const start_idx_obj = args[1] orelse return null;
    const start_idx_raw = c.PyLong_AsLongLong(start_idx_obj);
    // Guard the u32 cast: a negative value or one too large for u32 would make
    // @intCast undefined behavior in ReleaseFast.
    const start_idx = std.math.cast(u32, start_idx_raw) orelse {
        if (c.PyErr_Occurred() != null) c.PyErr_Clear();
        py.setError("_where_compile: start_idx out of range", .{});
        return null;
    };

    // Warm per-thread buffers, unless this is a re-entrant call — that one gets
    // private buffers so it cannot corrupt the outer call's partial assembly.
    const thread_buffers = &_thread_buffers;
    var private_buffers: ThreadBuffers = .{};
    const owns_thread_buffers = !thread_buffers.busy;
    const bufs = if (owns_thread_buffers) thread_buffers else &private_buffers;
    if (owns_thread_buffers) {
        thread_buffers.busy = true;
        bufs.sql.clearRetainingCapacity();
        bufs.scratch.clearRetainingCapacity();
        bufs.fragments.clearRetainingCapacity();
    }
    defer {
        if (owns_thread_buffers) {
            resetRetained(u8, &bufs.sql, assembly_allocator, SQL_BUF_RETAIN_CAP);
            resetRetained(u8, &bufs.scratch, assembly_allocator, SQL_BUF_RETAIN_CAP);
            resetRetained(Fragment, &bufs.fragments, assembly_allocator, FRAGMENT_RETAIN_CAP);
            thread_buffers.busy = false;
        } else {
            bufs.sql.deinit(assembly_allocator);
            bufs.scratch.deinit(assembly_allocator);
            bufs.fragments.deinit(assembly_allocator);
        }
    }

    const params = c.PyList_New(0) orelse return null;

    var assembly = Assembly{
        .sql = &bufs.sql,
        .scratch = &bufs.scratch,
        .fragments = &bufs.fragments,
        .params = params,
    };

    const next_idx = compileNode(node, start_idx, &assembly, 0) orelse {
        c.Py_DecRef(params);
        return null;
    };

    // Build return tuple (sql_string, params_list, next_idx)
    const sql_str = c.PyUnicode_FromStringAndSize(
        @ptrCast(assembly.sql.items.ptr),
        @intCast(assembly.sql.items.len),
    ) orelse {
        c.Py_DecRef(params);
        return null;
    };
    // checked: next_idx is a bind-parameter ordinal produced by the compile above, which
    // refuses a start index that does not fit u32 - so it is far inside the i64 newInt takes.
    const next_idx_py = py.newInt(@intCast(next_idx)) orelse {
        c.Py_DecRef(sql_str);
        c.Py_DecRef(params);
        return null;
    };

    const result = c.PyTuple_New(3) orelse {
        c.Py_DecRef(sql_str);
        c.Py_DecRef(params);
        c.Py_DecRef(next_idx_py);
        return null;
    };
    // PyTuple_SetItem steals references
    _ = c.PyTuple_SetItem(result, 0, sql_str);
    _ = c.PyTuple_SetItem(result, 1, params);
    _ = c.PyTuple_SetItem(result, 2, next_idx_py);
    return result;
}

/// Recursively compile a WhereNode into the assembly buffer, collecting params.
fn compileNode(
    node: *c.PyObject,
    start_idx: u32,
    assembly: *Assembly,
    depth: u32,
) ?u32 {
    if (depth >= MAX_COMPILE_DEPTH) {
        c.PyErr_SetString(
            c.PyExc_RecursionError,
            "_where_compile: WhereNode tree nests deeper than the compiler supports",
        );
        return null;
    }

    // Read attributes from WhereNode dataclass (slots=True)
    // Use cached interned attribute name PyObjects (no string hash on every call)
    const template_obj = c.PyObject_GetAttr(node, pynames.get(.template)) orelse return null;
    defer c.Py_DecRef(template_obj);
    const bind_values_obj = c.PyObject_GetAttr(node, pynames.get(.bind_values)) orelse return null;
    defer c.Py_DecRef(bind_values_obj);
    const children_obj = c.PyObject_GetAttr(node, pynames.get(.children)) orelse return null;
    defer c.Py_DecRef(children_obj);
    const negated_obj = c.PyObject_GetAttr(node, pynames.get(.negated)) orelse return null;
    defer c.Py_DecRef(negated_obj);

    var tmpl_len: c.Py_ssize_t = 0;
    const tmpl_ptr = c.PyUnicode_AsUTF8AndSize(template_obj, &tmpl_len);
    // A non-str/surrogate template leaves a pending exception; we treat it as an
    // empty template below, so clear it now to avoid corrupting a later call.
    if (tmpl_ptr == null) c.PyErr_Clear();
    const children_len_signed = c.PyList_Size(children_obj);
    if (children_len_signed < 0) return null; // children not a list — exception set
    const children_len: usize = @intCast(children_len_signed);
    const is_negated = (negated_obj == @as(*c.PyObject, @ptrCast(&c._Py_TrueStruct)));

    // Empty node check
    if ((tmpl_ptr == null or tmpl_len == 0) and children_len == 0) {
        return start_idx;
    }

    if (tmpl_ptr != null and tmpl_len > 0) {
        // Leaf node: split template on {} and reassemble with $N
        return compileLeaf(
            @as([*]const u8, @ptrCast(tmpl_ptr.?))[0..@intCast(tmpl_len)],
            bind_values_obj,
            start_idx,
            assembly,
            is_negated,
        );
    }

    // Branch node: compile children, join with connector
    const connector_obj = c.PyObject_GetAttr(node, pynames.get(.connector)) orelse return null;
    defer c.Py_DecRef(connector_obj);
    var conn_len: c.Py_ssize_t = 0;
    const conn_ptr = c.PyUnicode_AsUTF8AndSize(connector_obj, &conn_len);
    // A non-str connector leaves a pending exception behind; it is treated as
    // "not OR" below, so clear it rather than let it surface at some later call.
    if (conn_ptr == null) c.PyErr_Clear();

    const is_or = (conn_ptr != null and conn_len == 2 and
        @as([*]const u8, @ptrCast(conn_ptr.?))[0] == 'O' and
        @as([*]const u8, @ptrCast(conn_ptr.?))[1] == 'R');

    return compileBranch(children_obj, children_len, is_or, start_idx, assembly, is_negated, depth);
}

/// Compile a leaf node: template with {} → $N placeholders.
fn compileLeaf(
    template: []const u8,
    bind_values: *c.PyObject,
    start_idx: u32,
    assembly: *Assembly,
    negated: bool,
) ?u32 {
    // Append bind_values to params list
    const bv_len_signed = c.PyList_Size(bind_values);
    if (bv_len_signed < 0) return null; // bind_values not a list — exception set
    const bv_len: usize = @intCast(bv_len_signed);
    for (0..bv_len) |i| {
        // immutable: the leaf's bind_values, written only while the tree is built (see
        // compileBranch); the item goes straight into the params list, which takes its
        // own reference.
        const item = c.PyList_GetItem(bind_values, @intCast(i)) orelse return null; // borrowed
        if (c.PyList_Append(assembly.params, item) != 0) return null;
    }

    return renderTemplate(
        assembly_allocator,
        assembly.sql,
        template,
        start_idx,
        negated,
    ) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
}

/// Compile a branch node: children joined by AND/OR.
fn compileBranch(
    children: *c.PyObject,
    children_len: usize,
    is_or: bool,
    start_idx: u32,
    assembly: *Assembly,
    negated: bool,
    depth: u32,
) ?u32 {
    var idx = start_idx;

    // The fragment list is ONE per-thread stack shared by every recursion
    // level, not an array per level: this level's entries live above `base` and
    // are popped on the way out, so a branch may have any number of children.
    const base = assembly.fragments.items.len;
    defer assembly.fragments.shrinkRetainingCapacity(base);

    for (0..children_len) |i| {
        // immutable: a WhereNode tree is built by `_build_where_tree` for one compile
        // (the cache-miss path); its lists are written only while it is built, and a
        // node shared from a cache is never written after construction.
        const child = c.PyList_GetItem(children, @intCast(i)) orelse return null; // borrowed
        const before_len = assembly.sql.items.len;
        idx = compileNode(child, idx, assembly, depth + 1) orelse return null;
        if (assembly.sql.items.len > before_len) {
            assembly.fragments.append(
                assembly_allocator,
                .{ .start = before_len, .end = assembly.sql.items.len },
            ) catch {
                _ = c.PyErr_NoMemory();
                return null;
            };
        }
    }

    // Safe to hold this slice now: nothing appends to the fragment stack after
    // the child loop, so it cannot be reallocated out from under us.
    const parts = assembly.fragments.items[base..];
    if (parts.len == 0) return idx;

    joinFragments(
        assembly_allocator,
        assembly.sql,
        assembly.scratch,
        parts,
        is_or,
        negated,
    ) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };

    return idx;
}

// ---------------------------------------------------------------------------
// _where_cache_key(filters, excludes) → int
// ---------------------------------------------------------------------------

pub fn where_cache_key(_: ?*c.PyObject, args: [*]?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (nargs != 2) {
        py.setError("_where_cache_key requires 2 arguments", .{});
        return null;
    }

    var hash: u64 = FNV_OFFSET;
    hash = hashFilterList(hash, args[0].?);
    hash = fnv_u64(hash, 0xDEADBEEF); // separator
    hash = hashFilterList(hash, args[1].?);

    return py.newInt(@bitCast(hash));
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------
//
// The assembly primitives — `renderTemplate`, `joinFragments`,
// `formatPlaceholder`, `resetRetained` — are deliberately CPython-free, so the
// growth, retention and unbounded-fan-out behaviour is directly testable here.
// End-to-end parity against the Python reference lives in
// scripts/test_where_compile_fuzz.py.

test "formatPlaceholder renders every u32 boundary without a failure path" {
    var buf: [12]u8 = undefined;
    try std.testing.expectEqualStrings("$0", formatPlaceholder(&buf, 0));
    try std.testing.expectEqualStrings("$1", formatPlaceholder(&buf, 1));
    try std.testing.expectEqualStrings("$9", formatPlaceholder(&buf, 9));
    try std.testing.expectEqualStrings("$10", formatPlaceholder(&buf, 10));
    try std.testing.expectEqualStrings("$4294967295", formatPlaceholder(&buf, std.math.maxInt(u32)));
}

test "renderTemplate grows past any fixed buffer instead of truncating" {
    const gpa = std.testing.allocator;
    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);

    // ~23 KB of SQL — nearly three times the old fixed stack buffer.
    var template: std.ArrayList(u8) = .empty;
    defer template.deinit(gpa);
    var i: usize = 0;
    while (i < 1000) : (i += 1) try template.appendSlice(gpa, "\"column_name\" = {} AND ");

    const next = try renderTemplate(gpa, &sql, template.items, 1, false);
    try std.testing.expectEqual(@as(u32, 1001), next);
    // Every placeholder survived: 1000 of them, and the last one is $1000.
    try std.testing.expectEqual(@as(usize, 1000), std.mem.count(u8, sql.items, "= $"));
    try std.testing.expect(std.mem.find(u8, sql.items, "= $1000 AND") != null);
    try std.testing.expect(sql.items.len > 8192);
}

test "renderTemplate wraps a negated leaf and keeps literal braces" {
    const gpa = std.testing.allocator;
    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);

    const next = try renderTemplate(gpa, &sql, "j->'{a}' = {}", 7, true);
    try std.testing.expectEqualStrings("NOT (j->'{a}' = $7)", sql.items);
    try std.testing.expectEqual(@as(u32, 8), next);
}

test "joinFragments keeps every child past the old 64-child cap" {
    const gpa = std.testing.allocator;
    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);
    var scratch: std.ArrayList(u8) = .empty;
    defer scratch.deinit(gpa);
    var parts: std.ArrayList(Fragment) = .empty;
    defer parts.deinit(gpa);

    // 500 back-to-back fragments — the shape compileBranch leaves behind.
    var i: usize = 0;
    while (i < 500) : (i += 1) {
        const start = sql.items.len;
        try sql.appendSlice(gpa, "x");
        try parts.append(gpa, .{ .start = start, .end = sql.items.len });
    }

    try joinFragments(gpa, &sql, &scratch, parts.items, false, false);
    try std.testing.expectEqual(@as(usize, 500), std.mem.count(u8, sql.items, "x"));
    try std.testing.expectEqual(@as(usize, 499), std.mem.count(u8, sql.items, " AND "));
}

test "joinFragments parenthesises multi-part OR and honours negation" {
    const gpa = std.testing.allocator;
    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);
    var scratch: std.ArrayList(u8) = .empty;
    defer scratch.deinit(gpa);

    try sql.appendSlice(gpa, "ab");
    const two = [_]Fragment{ .{ .start = 0, .end = 1 }, .{ .start = 1, .end = 2 } };
    try joinFragments(gpa, &sql, &scratch, &two, true, true);
    try std.testing.expectEqualStrings("NOT ((a OR b))", sql.items);

    // A single part gets no OR parentheses — only the NOT wrapper.
    sql.clearRetainingCapacity();
    try sql.appendSlice(gpa, "a");
    const one = [_]Fragment{.{ .start = 0, .end = 1 }};
    try joinFragments(gpa, &sql, &scratch, &one, true, true);
    try std.testing.expectEqualStrings("NOT (a)", sql.items);
}

test "joinFragments leaves a lone un-negated fragment exactly as it found it" {
    const gpa = std.testing.allocator;
    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);
    var scratch: std.ArrayList(u8) = .empty;
    defer scratch.deinit(gpa);

    try sql.appendSlice(gpa, "PREFIX AND \"a\" = $1");
    const one = [_]Fragment{.{ .start = 11, .end = sql.items.len }};
    try joinFragments(gpa, &sql, &scratch, &one, true, false);
    try std.testing.expectEqualStrings("PREFIX AND \"a\" = $1", sql.items);
    try joinFragments(gpa, &sql, &scratch, &one, false, false);
    try std.testing.expectEqualStrings("PREFIX AND \"a\" = $1", sql.items);
}

test "joinFragments preserves a leading prefix it must not overwrite" {
    const gpa = std.testing.allocator;
    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);
    var scratch: std.ArrayList(u8) = .empty;
    defer scratch.deinit(gpa);

    // An outer level's already-emitted SQL sits before this branch's fragments;
    // the splice must start at the first fragment, not at index 0.
    try sql.appendSlice(gpa, "PREFIX AND ");
    const at = sql.items.len;
    try sql.appendSlice(gpa, "ab");
    const parts = [_]Fragment{ .{ .start = at, .end = at + 1 }, .{ .start = at + 1, .end = at + 2 } };
    try joinFragments(gpa, &sql, &scratch, &parts, false, false);
    try std.testing.expectEqualStrings("PREFIX AND a AND b", sql.items);
}

test "assembly buffers report OOM instead of dropping bytes" {
    var sql: std.ArrayList(u8) = .empty;
    try std.testing.expectError(
        error.OutOfMemory,
        renderTemplate(std.testing.failing_allocator, &sql, "a = {}", 1, false),
    );
}

test "resetRetained keeps warm capacity and sheds an oversized buffer" {
    const gpa = std.testing.allocator;
    var list: std.ArrayList(u8) = .empty;
    defer list.deinit(gpa);

    try list.appendSlice(gpa, "small clause");
    const warm = list.capacity;
    try std.testing.expect(warm > 0);
    resetRetained(u8, &list, gpa, SQL_BUF_RETAIN_CAP);
    try std.testing.expectEqual(@as(usize, 0), list.items.len);
    try std.testing.expectEqual(warm, list.capacity); // reused, no realloc

    // Grow past the retention cap: the memory is returned, not pinned.
    try list.appendNTimes(gpa, 'x', SQL_BUF_RETAIN_CAP + 1);
    try std.testing.expect(list.capacity > SQL_BUF_RETAIN_CAP);
    resetRetained(u8, &list, gpa, SQL_BUF_RETAIN_CAP);
    try std.testing.expectEqual(@as(usize, 0), list.capacity);
}

test "a warm buffer performs no allocator work on the next compile" {
    // std.testing.allocator would catch a leak, not a realloc, so count the
    // allocator calls directly: after warmup a same-shaped compile must not
    // touch the allocator at all.
    var counting = CountingAllocator{ .backing = std.testing.allocator };
    const gpa = counting.allocator();

    var sql: std.ArrayList(u8) = .empty;
    defer sql.deinit(gpa);

    _ = try renderTemplate(gpa, &sql, "\"a\" = {} AND \"b\" = {}", 1, false);
    resetRetained(u8, &sql, gpa, SQL_BUF_RETAIN_CAP);

    const warm_calls = counting.calls;
    _ = try renderTemplate(gpa, &sql, "\"a\" = {} AND \"b\" = {}", 1, false);
    try std.testing.expectEqual(warm_calls, counting.calls);
}

/// Allocator wrapper that counts every alloc/resize/remap call, so a test can
/// assert that a warmed-up buffer does zero allocator work.
const CountingAllocator = struct {
    backing: std.mem.Allocator,
    calls: usize = 0,

    fn allocator(self: *CountingAllocator) std.mem.Allocator {
        return .{
            .ptr = self,
            .vtable = &.{
                .alloc = alloc,
                .resize = resize,
                .remap = remap,
                .free = free,
            },
        };
    }

    fn alloc(ctx: *anyopaque, len: usize, alignment: std.mem.Alignment, ra: usize) ?[*]u8 {
        const self: *CountingAllocator = @ptrCast(@alignCast(ctx));
        self.calls += 1;
        return self.backing.rawAlloc(len, alignment, ra);
    }

    fn resize(ctx: *anyopaque, memory: []u8, alignment: std.mem.Alignment, new_len: usize, ra: usize) bool {
        const self: *CountingAllocator = @ptrCast(@alignCast(ctx));
        self.calls += 1;
        return self.backing.rawResize(memory, alignment, new_len, ra);
    }

    fn remap(ctx: *anyopaque, memory: []u8, alignment: std.mem.Alignment, new_len: usize, ra: usize) ?[*]u8 {
        const self: *CountingAllocator = @ptrCast(@alignCast(ctx));
        self.calls += 1;
        return self.backing.rawRemap(memory, alignment, new_len, ra);
    }

    fn free(ctx: *anyopaque, memory: []u8, alignment: std.mem.Alignment, ra: usize) void {
        const self: *CountingAllocator = @ptrCast(@alignCast(ctx));
        self.backing.rawFree(memory, alignment, ra);
    }
};
