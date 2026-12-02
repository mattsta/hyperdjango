// router_bridge.zig — Expose the Zig radix trie router to Python.
//
// Provides a C API for Python to use the native radix trie router
// for URL resolution, bypassing regex-based routing entirely.
//
// API:
//   _router_new() → handle (int)
//   _router_add(handle, method, pattern, handler_key, route, names, converters) → None
//   _router_finalize(handle) → None
//   _router_resolve(handle, method, path) → route | (route, params) | (route, None) | None
//   _router_free(handle) → None
//   _router_bridge_stats() → dict
//   _path_param_convert(kind, text) → value (ValueError when text is not that converter's)
//
// ── What a resolve may not do ───────────────────────────────────────────────
//
// The registry used to be a growable `ArrayListUnmanaged` behind one
// process-global `pthread_rwlock_t`, read-locked on EVERY resolve so that a
// concurrent `router_new` could not realloc the backing store and a concurrent
// `router_free` could not deinit a router under a reader. It was correct and it
// did not scale: a reader lock is a read-modify-write on ONE cache line, so
// twenty-four threads resolving a few hundred nanoseconds apart spend their time
// passing that line between cores. Measured, the trie answered 3.28 M resolves/s
// on one thread and 3.34 M/s on twenty-four — a process-wide ceiling that no
// amount of work removed from the Python side above it could lift.
//
// Nothing on the resolve path takes a lock now, and nothing on it writes to a
// line another thread reads. What replaced the lock is `reader_epoch.zig`:
// readers announce themselves in a slot of their own, writers publish and then
// either wait or retire. The server's route table uses the same mechanism, but
// this is a SEPARATE INSTANTIATION of it with its own slot pool, barrier and
// retirement list, because the two tables have nothing to do with each other —
// a `Router` freed by Python's garbage collector must not wait on an HTTP
// stream, and an HTTP route registration must not park a Python thread
// resolving an unrelated router.
//
//   * The registry's SHAPE is fixed at compile time — `MAX_ROUTERS` cells that
//     never move — so there is no table to publish or retire, only cells. A
//     resolve reads its cell with one load.
//   * A cell holds a `RouterBox`, and a box is immutable once published.
//   * `router_free` publishes null into the cell and RETIRES the box: it records
//     which reader slots have a resolve inside them right now, and the box is
//     destroyed only once each of those slots has been seen empty again. It
//     never waits, which matters because a resolve allocates Python objects and
//     may therefore run the garbage collector — and the collector may drop the
//     last reference to a `Router` and call back in here, on the very thread
//     whose slot is occupied.
//   * `router_add` and `router_finalize` mutate a trie in place, which a reader
//     cannot be walking, so they raise a barrier and wait for every window to
//     drain. They release the Python thread state while they wait, so a reader
//     that is mid-collection is not waited on by a thread the collector is
//     itself waiting for.
//
// ── The handle-lifetime rule ────────────────────────────────────────────────
//
// A handle resolved after its router was freed FAILS CLOSED: it raises the
// registry's `ValueError`, and it does so even when the cell it names has since
// been handed to a different router. That is what the generation in the handle
// is for — the cell index alone cannot tell "freed" from "freed and reused", and
// answering a stale handle with somebody else's routes is a worse failure than
// answering it with an error. A handle is `(generation << INDEX_BITS) | index`;
// a resolve accepts it only when the box in that cell still carries that
// generation. Reuse of a cell is therefore safe, which is what keeps the fixed
// registry from being a leak in a process that creates and frees routers.

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const lifetime = @import("lifetime.zig");
const router_mod = @import("router.zig");
const path_param = @import("path_param.zig");
const reader_epoch = @import("reader_epoch.zig");

const allocator = std.heap.c_allocator;

// ── What a match hands back ──────────────────────────────────────────────────
//
// A resolve used to answer with a STRING — the key the route was registered
// under — and a dict keyed by the names the trie carries. Python then hashed
// that fresh string through a shared dict to find the route record, compared
// the trie's parameter names against the record's own, and built a SECOND dict
// by running each value through the record's converter. Every one of those
// steps was work the process had already done once, at registration, and was
// redoing per request: the record was found by a text lookup for a route the
// trie had just identified, and the name strings were rebuilt from bytes the
// record already held.
//
// A registration now hands the trie the RECORD, its parameter names and its
// converters, and the trie hands them straight back on a match. What a resolve
// allocates is what is genuinely new — one dict and one string per captured
// value, an integer where a converter asks for one — and a match with no
// parameters allocates nothing at all: it returns the record itself.
//
// This rests on the records being process-lifetime objects, which `router_add`
// enforces by pinning everything it is given. A trie that outlives the Python
// objects it points at would hand back freed memory; a pinned object is never
// freed, and pinning is also what makes returning it free of a reference count
// that every request thread would otherwise write to the same cache line.

/// A registered route, as a match should return it. One per `router_add` call,
/// owned by the router's box and indexed by the payload stamped into the trie.
const Binding = struct {
    /// The record `resolve` returns. Pinned.
    route: *c.PyObject,
    /// The route's own parameter names, in the order its pattern declares them
    /// — which is the order the trie captures values in. Used as dict keys
    /// directly, so a resolve never builds a name. Pinned.
    names: [router_mod.MAX_ROUTE_PARAMS]?*c.PyObject,
    /// Positional with `names`: a callable the resolve applies — a converter an
    /// application added — or null when the position is judged natively (see
    /// `kinds`) or the captured text IS the value. Pinned.
    converters: [router_mod.MAX_ROUTE_PARAMS]?*c.PyObject,
    /// Positional with `names`: the built-in converter whose grammar
    /// (path_param.zig) reads this position, or null. A route names one by its
    /// converter's name (`"int"`, `"uuid"`, ...); the `int`, `float` and `bool`
    /// types handed as callables are read the same way, because `float("nan")`
    /// and `bool("false")` are not what a path converter means.
    kinds: [router_mod.MAX_ROUTE_PARAMS]?path_param.Kind,
    /// How many of the two arrays above are populated.
    count: usize,
};

// ── Registry ─────────────────────────────────────────────────────────────────

/// Cells in the registry — live routers, not routers ever created: a freed cell
/// is reused, and the generation in the handle is what keeps that safe. One
/// pointer per cell, so the whole table is a fixed 32 KiB that never moves and
/// never needs a lock to be indexed.
const MAX_ROUTERS: usize = 4096;

/// `MAX_ROUTERS == 1 << INDEX_BITS`. The low bits of a handle are the cell, the
/// rest is the generation.
const INDEX_BITS: u6 = 12;
const INDEX_MASK: u64 = MAX_ROUTERS - 1;

/// Generations are handed out one per router ever created and ride in the upper
/// bits of a signed handle, so this is where they stop. A process would have to
/// create a router every nanosecond for seventy years to reach it.
const MAX_GENERATION: u64 = @as(u64, 1) << (63 - INDEX_BITS);

/// A router and the generation that distinguishes it from every other router
/// that has occupied the same cell. `generation` is immutable once published;
/// `router` is mutated only by `router_add`/`router_finalize`, which hold the
/// barrier below.
const RouterBox = struct {
    generation: u64,
    router: router_mod.Router,
    /// One entry per registration, in registration order. The trie stamps
    /// `index + 1` beside the handler key, so zero still means "nothing bound".
    /// Appended to only under the exclusive barrier, because appending may move
    /// the backing array and a resolve reads it by index.
    bindings: std.ArrayList(Binding) = .empty,

    fn destroy(ctx: *anyopaque) void {
        const self: *RouterBox = @ptrCast(@alignCast(ctx));
        // The Python objects a binding names are pinned, so there is nothing to
        // give back here — only the table that pointed at them.
        self.bindings.deinit(allocator);
        self.router.deinit();
        allocator.destroy(self);
    }
};

// bounded: MAX_ROUTERS cells, a compile-time constant; a `router_new` that finds no free
// cell refuses rather than growing this.
var registry: [MAX_ROUTERS]?*RouterBox = @splat(null);

/// The next generation to hand out. Written only under `writers_mutex`.
var next_generation: u64 = 1;

/// Cells currently holding a box, and the routers refused for want of one. Both
/// written only under `writers_mutex`, both read out through the stats.
var live_routers: usize = 0;
var registry_full_refusals: u64 = 0;

/// Routers that could not be retired and will therefore never be destroyed.
/// Nothing but an allocation failure inside the retirement produces one, and
/// stranding is the only safe answer there: the alternative is destroying a trie
/// a resolve is walking. Written only under `writers_mutex`.
var stranded_routers: u64 = 0;

/// Serialises `router_new` / `router_add` / `router_finalize` / `router_free`
/// against each other. Not taken by `router_resolve`, which is the entire point:
/// registration is a startup, hot-reload and teardown operation, and a resolve
/// is a per-request one.
var writers_mutex: py.Mutex = .{};

/// Take the writers' mutex without holding the Python thread state across the
/// wait.
///
/// Every blocking wait in this file has to be one a garbage collection can run
/// through. A resolve allocates Python objects, so a collection can start inside
/// one; a collection stops the world, which means waiting for every ATTACHED
/// thread; and a collection can drop the last reference to a `Router` and call
/// straight back in here through `Router.__del__`. A registration that sat on
/// this mutex attached would then be a thread the collector is waiting for,
/// waiting for a thread the collector has stopped.
///
/// `lockDetaching` is exactly that wait, and free when nobody holds the mutex:
/// one trylock, with no detach/reattach pair on the uncontended path. The
/// holder runs Python under it (it raises refusals, drops references), which is
/// why every site takes it this way.
fn lockWriters() void {
    writers_mutex.lockDetaching();
}

/// The two halves of a handle.
const Handle = struct {
    generation: u64,
    index: usize,
};

fn encodeHandle(generation: u64, index: usize) i64 {
    // checked: `generation` is refused at MAX_GENERATION and `index` is below MAX_ROUTERS,
    // so the shift leaves the sign bit clear.
    return @intCast((generation << INDEX_BITS) | index);
}

/// Split a handle, or null when it cannot be one this registry issued — zero or
/// negative, which no encoding produces.
fn decodeHandle(handle: c_long) ?Handle {
    if (handle <= 0) return null;
    // checked: the line above refuses everything at or below zero, so what is left of a
    // c_long is exactly the non-negative half a u64 holds.
    const bits: u64 = @intCast(handle);
    // bounded: INDEX_MASK is MAX_ROUTERS - 1, so the index is inside the table by
    // construction whatever the handle holds; the generation is what is left.
    const index: usize = @intCast(bits & INDEX_MASK);
    return .{ .generation = bits >> INDEX_BITS, .index = index };
}

/// The router a handle names, or null with the registry's `ValueError` already
/// set. A caller on the resolve path must hold its reader window across BOTH
/// this call and every use of what it returns.
fn lookup(handle: c_long) ?*router_mod.Router {
    const box = lookupBox(handle) orelse return null;
    return &box.router;
}

/// The whole box a handle names — the trie AND the bindings a match is answered
/// from, which have to be read under the same window as the trie that indexes
/// them. Same failure contract as `lookup`.
fn lookupBox(handle: c_long) ?*RouterBox {
    const parts = decodeHandle(handle) orelse {
        py.setInvalidHandle("router", handle);
        return null;
    };
    // Sequentially consistent, paired with the store in `router_free`: a resolve
    // that reads the box before that store is counted by the census `retire`
    // takes after it. Under acquire/release alone both sides could observe the
    // other's earlier state, which is exactly the case where a retirement would
    // miss a live reader.
    const box = @atomicLoad(?*RouterBox, &registry[parts.index], .seq_cst) orelse {
        py.setInvalidHandle("router", handle);
        return null;
    };
    if (box.generation != parts.generation) {
        // The cell has been handed to another router since this handle was
        // issued. A stale handle is a bad handle, not a different router.
        py.setInvalidHandle("router", handle);
        return null;
    }
    return box;
}

// ── Reader epoch ─────────────────────────────────────────────────────────────
//
// One slot per thread that has ever resolved, a barrier for the writers that
// mutate a trie in place, and a retirement list for the one that does not wait.
// The mechanism is `reader_epoch.ReaderEpoch`, which the server's route table
// instantiates separately for itself; this is the registry's own instantiation,
// with its own slot pool, its own barrier, its own writers' mutex and its own
// retirement list, sharing nothing with the other.
//
// The two knobs that make it this table's. A resolve is answered entirely
// inside its window — everything it hands back is either pinned or freshly
// built — so the window IS the borrow, and one packed word carries both, which
// is what keeps a resolve down to a single read-modify-write on its own cache
// line. And a claim releases the Python thread state while it waits, because a
// resolve allocates Python objects and can therefore be inside a garbage
// collection, and the collection can be what called in here.
//
// Writers exclude each other inside `Epoch.beginExclusive`. The registry mutex
// below is a separate lock covering a separate thing — the cell table, the
// generation counter, the live-router count — and where a registration holds
// both the order is registry then epoch, the only order there is.

const Epoch = reader_epoch.ReaderEpoch(reader_epoch.router_bridge_config);

// ── Python API ───────────────────────────────────────────────────────────────

/// _router_new() → int handle
pub fn router_new(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    lockWriters();
    defer writers_mutex.unlock();

    // Every registration is also a chance to destroy what an earlier free could
    // not, so a process that keeps creating routers never accumulates them.
    Epoch.reclaim();

    if (next_generation >= MAX_GENERATION) {
        py.setError("router: registry has issued every handle it can", .{});
        return null;
    }

    var index: usize = 0;
    while (index < MAX_ROUTERS) : (index += 1) {
        // Only writers store to a cell and they are serialised here, so a plain
        // load sees the current occupant.
        if (registry[index] == null) break;
    }
    if (index == MAX_ROUTERS) {
        registry_full_refusals += 1;
        py.setError("router: registry full ({d} live routers)", .{MAX_ROUTERS});
        return null;
    }

    const box = allocator.create(RouterBox) catch {
        py.setMemoryError("router: allocation failed", .{});
        return null;
    };
    const new_router = router_mod.Router.init(allocator) catch {
        allocator.destroy(box);
        py.setMemoryError("router: allocation failed", .{});
        return null;
    };
    box.* = .{ .generation = next_generation, .router = new_router };

    const result = py.newInt(encodeHandle(box.generation, index)) orelse {
        box.router.deinit();
        allocator.destroy(box);
        return null;
    };

    // Published last, and with release ordering: a resolve that sees the box
    // sees it fully built.
    @atomicStore(?*RouterBox, &registry[index], box, .release);
    next_generation += 1;
    live_routers += 1;
    return result;
}

/// Take every trie exclusively on behalf of a Python caller — the claim itself
/// serialises writers and releases the thread state for the wait. Returns false
/// with the error already set, and having taken nothing.
fn beginExclusiveForPython(handle: c_long) bool {
    if (Epoch.beginExclusive()) return true;
    py.setError("router {d} is being resolved and cannot be modified", .{handle});
    return false;
}

/// Read one binding out of the `names` / `converters` tuples a registration
/// hands over, pinning everything it keeps. Returns false with a Python
/// exception set.
///
/// Everything kept here is kept for the life of the PROCESS, because the trie
/// holds a bare pointer to it and there is no moment at which that pointer is
/// known to be unreachable — a resolve may be inside the trie on another thread
/// at any instant. Pinning is therefore not an optimisation here but the thing
/// that makes the pointer safe, and it is done at this boundary rather than
/// trusted to the caller so that a route registered from anywhere obeys it.
fn readBinding(route: *c.PyObject, names_obj: *c.PyObject, converters_obj: *c.PyObject, out: *Binding) bool {
    if (c.PyTuple_Check(names_obj) == 0 or c.PyTuple_Check(converters_obj) == 0) {
        py.setTypeError("router: parameter names and converters must each be a tuple", .{});
        return false;
    }
    const count = c.PyTuple_Size(names_obj);
    if (count != c.PyTuple_Size(converters_obj)) {
        py.setValueError("router: a route needs one converter per parameter name", .{});
        return false;
    }
    // bounded: MAX_ROUTE_PARAMS — the same ceiling `addRoute` refuses a pattern by, so a
    // route that fits in the trie fits in these arrays.
    if (count < 0 or count > router_mod.MAX_ROUTE_PARAMS) {
        py.setValueError(
            "router: a route may declare at most {d} parameters, got {d}",
            .{ router_mod.MAX_ROUTE_PARAMS, count },
        );
        return false;
    }

    out.* = .{
        .route = route,
        .names = @splat(null),
        .converters = @splat(null),
        .kinds = @splat(null),
        // bounded: MAX_ROUTE_PARAMS — the refusal directly above returns for anything
        // negative or above that ceiling, so what is left is a count both arrays hold.
        .count = @intCast(count),
    };

    var i: c.Py_ssize_t = 0;
    while (i < count) : (i += 1) {
        // Borrowed from the tuples, which the caller holds for the duration of
        // this call; pinned below, which is what makes keeping them safe.
        const name = c.PyTuple_GetItem(names_obj, i) orelse return false;
        if (c.PyUnicode_Check(name) == 0) {
            py.setTypeError("router: every parameter name must be a str", .{});
            return false;
        }
        const conv = c.PyTuple_GetItem(converters_obj, i) orelse return false;
        lifetime.pin(name);
        // bounded: `i` is below `count`, which is at or below MAX_ROUTE_PARAMS by the
        // refusal above, so both writes are inside the arrays.
        const idx: usize = @intCast(i);
        out.names[idx] = name;
        if (py.isNone(conv)) continue;
        if (c.PyUnicode_Check(conv) != 0) {
            var name_len: c.Py_ssize_t = 0;
            const name_ptr = c.PyUnicode_AsUTF8AndSize(conv, &name_len) orelse return false;
            // checked: the pointer and a non-negative length come together from one successful
            // PyUnicode_AsUTF8AndSize.
            const kind_name = name_ptr[0..@intCast(name_len)];
            const kind = path_param.Kind.fromName(kind_name) orelse {
                py.setValueError("router: unknown path converter '{s}'", .{kind_name});
                return false;
            };
            if (kind != .str) out.kinds[idx] = kind;
            continue;
        }
        if (builtinTypeKind(conv)) |kind| {
            out.kinds[idx] = kind;
            continue;
        }
        lifetime.pin(conv);
        out.converters[idx] = conv;
    }
    lifetime.pin(route);
    return true;
}

/// _router_add(handle, method, pattern, handler_key, route, names, converters) → None
///
/// `route` is the record a match returns, `names` its parameter names in the
/// order the pattern declares them, and `converters` what to make of each
/// captured value: `None` to keep the text, a built-in converter's name
/// (`"int"`, `"float"`, `"bool"`, `"uuid"`, `"slug"`) or the `int`/`float`/
/// `bool` type to read it with that converter's grammar (path_param.zig), or
/// any other callable to call. A captured value the converter refuses makes the
/// resolve answer `(route, None)`. The record and names are pinned for the
/// life of the process, as are callables — see `readBinding`.
pub fn router_add(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = -1;
    var method_c: [*c]const u8 = null;
    var pattern_c: [*c]const u8 = null;
    var key_c: [*c]const u8 = null;
    var route_obj: ?*c.PyObject = null;
    var names_obj: ?*c.PyObject = null;
    var converters_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(
        args,
        "lsssOOO",
        &handle,
        &method_c,
        &pattern_c,
        &key_c,
        &route_obj,
        &names_obj,
        &converters_obj,
    ) == 0) return null;

    var binding: Binding = undefined;
    if (!readBinding(route_obj.?, names_obj.?, converters_obj.?, &binding)) return null;

    lockWriters();
    defer writers_mutex.unlock();

    const box = lookupBox(handle) orelse return null;

    // Inserting a route reallocates a node's child array and frees the old one,
    // which no resolve may be walking. The binding table is appended to inside
    // the same barrier for the same reason: growing it moves the array a resolve
    // reads its entry out of by index.
    if (!beginExclusiveForPython(handle)) return null;
    defer Epoch.endExclusive();

    box.bindings.append(allocator, binding) catch {
        py.setError("router: out of memory binding route: {s}", .{std.mem.span(pattern_c)});
        return null;
    };
    // Zero means "nothing bound", so the payload is one past the index.
    const payload = box.bindings.items.len;

    const pattern = std.mem.span(pattern_c);
    const r = &box.router;
    r.addRouteBound(
        std.mem.span(method_c),
        pattern,
        .{ .key = std.mem.span(key_c), .data = payload },
    ) catch |err| {
        // A refused registration leaves nothing behind, the binding included.
        box.bindings.items.len -= 1;
        // A malformed pattern is a defect in the caller's route table, so it
        // raises ValueError naming the exact typo instead of registering
        // something subtly different. Either way the trie is left untouched.
        switch (err) {
            error.InvalidPath => py.setValueError("router: pattern must start with '/': {s}", .{pattern}),
            error.UnclosedParam => py.setValueError("router: unclosed '{{' in pattern: {s}", .{pattern}),
            error.EmptyParamName => py.setValueError("router: empty parameter name in pattern: {s}", .{pattern}),
            error.MalformedParam => py.setValueError("router: misplaced '{{' or '}}' in pattern: {s}", .{pattern}),
            error.UnnamedWildcard => py.setValueError("router: wildcard needs a name (e.g. '*path') in pattern: {s}", .{pattern}),
            error.WildcardNotLast => py.setValueError(
                "router: a wildcard ('*name' or '{{name:path}}') matches every remaining " ++
                    "segment, so nothing written after it can match. Move it to the end " ++
                    "of the pattern, or use a single-segment parameter: {s}",
                .{pattern},
            ),
            error.TooManyParams => py.setValueError(
                "router: pattern declares more than {d} parameters, which a match cannot carry: {s}",
                .{ router_mod.MAX_ROUTE_PARAMS, pattern },
            ),
            error.OutOfMemory => py.setError("router: out of memory adding route: {s}", .{pattern}),
        }
        return null;
    };

    return py.pyNone();
}

/// What a converter made of one captured value.
const Converted = union(enum) {
    /// The value, a new reference.
    value: *c.PyObject,
    /// The converter refused this text — `int` handed something that is not a
    /// number, a caller's converter raising ValueError or TypeError. Python's
    /// resolve turned that into "no route matched", and so does this: the
    /// exception is cleared here and the whole resolve answers empty-handed.
    refused,
    /// Something else went wrong and the exception stands.
    failed,
};

fn classifyConverterError() Converted {
    if (c.PyErr_ExceptionMatches(c.PyExc_ValueError) != 0 or
        c.PyErr_ExceptionMatches(c.PyExc_TypeError) != 0)
    {
        c.PyErr_Clear();
        return .refused;
    }
    return .failed;
}

/// The built-in converter a Python type stands for when a route hands the type
/// itself as the converter: `int`, `float` and `bool` read the path grammar in
/// path_param.zig, not `int(text)` / `float(text)` / `bool(text)` — the last of
/// which is True for "false".
fn builtinTypeKind(conv: *c.PyObject) ?path_param.Kind {
    if (conv == @as(*c.PyObject, @ptrCast(&c.PyLong_Type))) return .int;
    if (conv == @as(*c.PyObject, @ptrCast(&c.PyFloat_Type))) return .float;
    if (conv == @as(*c.PyObject, @ptrCast(&c.PyBool_Type))) return .bool_val;
    return null;
}

/// Apply an application's own converter to the text a match captured.
fn applyConverter(conv: *c.PyObject, text: *c.PyObject) Converted {
    const out = c.PyObject_CallOneArg(conv, text) orelse return classifyConverterError();
    return .{ .value = out };
}

/// Read captured bytes with a built-in converter's grammar. The text is what
/// the caller resolved — an ASGI server's already-decoded path — so it is NOT
/// percent-decoded again here: `%2531` must stay the four characters it is.
fn applyKind(kind: path_param.Kind, bytes: []const u8) Converted {
    const parsed = path_param.parse(kind, bytes) orelse return .refused;
    const obj: ?*c.PyObject = switch (parsed) {
        .int => |n| c.PyLong_FromLongLong(n),
        .float => |f| c.PyFloat_FromDouble(f),
        .boolean => |b| c.PyBool_FromLong(if (b) 1 else 0),
        .text => |s| py.newString(s),
    };
    return if (obj) |o| .{ .value = o } else .failed;
}

/// _path_param_convert(kind_name, text) → value
///
/// One captured value read by a built-in converter, raising ValueError when the
/// text is not that converter's. What `Route.match` uses, so the regex-matching
/// path and the trie can never disagree about a converter.
pub fn path_param_convert(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var kind_c: [*c]const u8 = null;
    var text_c: [*c]const u8 = null;
    var text_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "ss#", &kind_c, &text_c, &text_len) == 0) return null;
    const kind_name = std.mem.span(kind_c);
    const kind = path_param.Kind.fromName(kind_name) orelse {
        py.setValueError("unknown path converter '{s}'", .{kind_name});
        return null;
    };
    // checked: the pointer and the non-negative length come together from one successful parse.
    const text = text_c[0..@intCast(text_len)];
    return switch (applyKind(kind, text)) {
        .value => |v| v,
        .refused => blk: {
            py.setValueError("path segment does not read as {s}", .{kind_name});
            break :blk null;
        },
        .failed => null,
    };
}

/// _router_resolve(handle, method, path) →
///   * the bound record, when the match captured nothing;
///   * `(record, {name: value, ...})`, when it captured something;
///   * `(record, None)`, when a converter refused a captured value — the caller
///     still has to see WHICH route matched, because an unslashed path whose
///     pattern is slashed is a redirect before it is ever a conversion;
///   * `None`, when nothing matched.
///
/// The no-parameter answer allocates NOTHING: the record is pinned, so handing
/// it back is a pointer, not a reference count. That case is most of a served
/// application's traffic.
pub fn router_resolve(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = -1;
    var method_c: [*c]const u8 = null;
    var path_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "lss", &handle, &method_c, &path_c) == 0) return null;

    // The window covers the cell load, the trie walk AND the result building: a
    // match names a binding by index into a table the router owns, so the router
    // has to outlive everything read out of it. No lock, and the only write is
    // to this thread's own cache line.
    const s = Epoch.slot();
    Epoch.enter(s);
    defer Epoch.leave(s);

    const box = lookupBox(handle) orelse return null;

    // `findRouteInto` rather than `findRoute`: the latter returns the match by
    // value, and a match carries the fixed parameter buffer, so every resolve
    // paid a ~512-byte copy for parameters it mostly does not have.
    var match: router_mod.RouteMatch = undefined;
    match.owned_values = .empty;
    if (!box.router.findRouteInto(std.mem.span(method_c), std.mem.span(path_c), &match)) {
        match.deinit();
        return py.pyNone();
    }
    defer match.deinit();

    // Every route reaches the trie through `router_add`, which binds before it
    // inserts, so a matched handler with no binding is a trie this module did
    // not build. Say so rather than answering with a route nobody registered.
    if (match.data == 0 or match.data > box.bindings.items.len) {
        py.setError(
            "router {d}: matched a route with no record bound to it",
            .{handle},
        );
        return null;
    }
    // bounded: `match.data` is checked against the table's length one line above, and it
    // is one PAST the index by construction.
    const binding = &box.bindings.items[match.data - 1];

    const entries = match.params.entries();
    if (entries.len == 0) return py.incref(binding.route);

    const params_dict = py.newDict() orelse return null;
    for (entries, 0..) |param, i| {
        // The route's own name for this position, which is already a Python
        // string and already pinned; only a capture the route does not declare
        // — a wildcard registered outside the pattern grammar — needs one built.
        var key_obj: *c.PyObject = undefined;
        var key_owned = false;
        if (i < binding.count) {
            key_obj = binding.names[i].?;
        } else {
            key_obj = py.newString(param.key) orelse {
                c.Py_DecRef(params_dict);
                return null;
            };
            key_owned = true;
        }
        defer if (key_owned) c.Py_DecRef(key_obj);

        // A built-in converter reads the captured bytes directly — no text
        // object is built for a value that becomes an int.
        const kind: ?path_param.Kind = if (i < binding.count) binding.kinds[i] else null;
        var value: *c.PyObject = undefined;
        if (kind) |k| {
            switch (applyKind(k, param.value)) {
                .value => |converted| value = converted,
                .refused => {
                    c.Py_DecRef(params_dict);
                    return c.PyTuple_Pack(2, binding.route, py.noneBorrowed());
                },
                .failed => {
                    c.Py_DecRef(params_dict);
                    return null;
                },
            }
        } else {
            const text = py.newString(param.value) orelse {
                c.Py_DecRef(params_dict);
                return null;
            };
            value = text;
            if (i < binding.count) {
                if (binding.converters[i]) |conv| {
                    switch (applyConverter(conv, text)) {
                        .value => |converted| {
                            c.Py_DecRef(text);
                            value = converted;
                        },
                        .refused => {
                            c.Py_DecRef(text);
                            c.Py_DecRef(params_dict);
                            return c.PyTuple_Pack(2, binding.route, py.noneBorrowed());
                        },
                        .failed => {
                            c.Py_DecRef(text);
                            c.Py_DecRef(params_dict);
                            return null;
                        },
                    }
                }
            }
        }

        const rc = c.PyDict_SetItem(params_dict, key_obj, value);
        c.Py_DecRef(value);
        if (rc != 0) {
            c.Py_DecRef(params_dict);
            return null;
        }
    }

    const result = c.PyTuple_Pack(2, binding.route, params_dict);
    c.Py_DecRef(params_dict);
    return result;
}

/// _router_finalize(handle) → None
/// Optimize the router: sort children, compress single-child chains.
/// Call after all routes are registered, before serving requests.
pub fn router_finalize(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;

    lockWriters();
    defer writers_mutex.unlock();

    const r = lookup(handle) orelse return null;

    // Compression rewrites the trie in place and frees the displaced keys
    // outright, so no resolve may be walking it.
    if (!beginExclusiveForPython(handle)) return null;
    defer Epoch.endExclusive();

    // The refusal below exists for the serving trie, which is not reachable from
    // here; it is surfaced rather than swallowed so that a future router which
    // DOES hand out borrows cannot be quietly restructured under them.
    r.finalize() catch {
        py.setError("router {d} is serving requests and cannot be compressed", .{handle});
        return null;
    };

    return py.pyNone();
}

/// _router_free(handle) → None
pub fn router_free(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;

    lockWriters();
    defer writers_mutex.unlock();

    // Freeing is not exempt from the handle rule. A free that accepted anything
    // was the reason a double-free and a typo'd handle both looked like success,
    // and the router the caller meant to release stayed alive with nobody
    // holding it.
    const parts = decodeHandle(handle) orelse {
        py.setInvalidHandle("router", handle);
        return null;
    };
    const box = @atomicLoad(?*RouterBox, &registry[parts.index], .seq_cst) orelse {
        py.setInvalidHandle("router", handle);
        return null;
    };
    if (box.generation != parts.generation) {
        py.setInvalidHandle("router", handle);
        return null;
    }

    // Publish the cell as empty FIRST, sequentially consistent against the load
    // in `lookup`: a resolve that read this box before the store is counted by
    // the census `retire` takes next, and one that reads the cell after it gets
    // null and fails closed. Then the BOX waits for those readers rather than
    // this call waiting for them — a resolve allocates Python objects, so it can
    // be inside the garbage collector, and the collector can be what called in
    // here.
    @atomicStore(?*RouterBox, &registry[parts.index], null, .seq_cst);
    live_routers -= 1;

    if (!Epoch.retire(box, RouterBox.destroy)) {
        // Nothing but an allocation failure reaches here. The handle is gone
        // either way; the memory is stranded rather than destroyed under a
        // reader, and counted so that the stats say it happened.
        stranded_routers += 1;
        return py.pyNone();
    }
    Epoch.reclaim();

    return py.pyNone();
}

/// _router_bridge_stats() → dict
///
/// What the registry holds, and how the lock-free read has been behaving.
///
/// `pending_retired` is the one number that is not a size: it counts freed
/// routers still waiting for the resolves that could be inside them, and it
/// settles to zero once the resolves stop and one more registration drives
/// reclamation — which is what makes "creating and freeing routers under load
/// does not accumulate them" an assertion rather than an inference.
///
/// The `reader_slot*` numbers say how the slots have been handed out: how many
/// threads have ever resolved, how many of those ran past the end of the pool
/// and reused a slot, and how many of THOSE found no quiet slot and shared a
/// live one. The last is what makes a retirement wait on two threads' resolves
/// instead of one.
///
/// `exclusive_writer_waits` counts registrations that found another registration
/// already holding the trie and had to queue behind it, and it exists because
/// that exclusion is the claim's own rather than a fact about who calls it:
/// a number that moves is the exclusion doing something.
pub fn router_bridge_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    lockWriters();
    const claims = Epoch.slotClaims();
    const exclusive = Epoch.exclusiveStats();
    // bounded: the counts written out in full immediately below, a compile-time table.
    const counts = [_]struct { name: [*c]const u8, value: c_long }{
        .{ .name = "capacity", .value = @intCast(MAX_ROUTERS) },
        .{ .name = "live_routers", .value = @intCast(live_routers) },
        .{ .name = "handles_issued", .value = @intCast(next_generation - 1) },
        .{ .name = "registry_full_refusals", .value = @intCast(registry_full_refusals) },
        .{ .name = "stranded_routers", .value = @intCast(stranded_routers) },
        .{ .name = "pending_retired", .value = @intCast(Epoch.pendingRetired()) },
        .{ .name = "reader_slots", .value = @intCast(Epoch.SLOTS) },
        .{ .name = "reader_slots_claimed", .value = @intCast(claims.claimed) },
        .{ .name = "reader_slot_recycles", .value = @intCast(claims.recycled) },
        .{ .name = "reader_slot_busy_shares", .value = @intCast(claims.busy_shares) },
        .{ .name = "exclusive_writer_waits", .value = @intCast(exclusive.writer_waits) },
        .{ .name = "exclusive_timeouts", .value = @intCast(exclusive.timeouts) },
    };
    writers_mutex.unlock();

    const d = c.PyDict_New() orelse return null;
    for (counts) |f| {
        const v = c.PyLong_FromLong(f.value) orelse {
            c.Py_DecRef(d);
            return null;
        };
        const rc: c_int = if (py.dictSetCStr(d, f.name, v)) 0 else -1;
        c.Py_DecRef(v);
        if (rc != 0) {
            c.Py_DecRef(d);
            return null;
        }
    }
    return d;
}

// ── Tests ────────────────────────────────────────────────────────────────────

// ── Tests ────────────────────────────────────────────────────────────────────
//
// The reader epoch's own properties — windows, barriers, writer exclusion,
// retirement — are tested against this instantiation in `reader_epoch.zig`,
// which is where its internals are reachable. What is left here is what belongs
// to the registry itself: how a handle is built and what a cell answers.

test "a handle carries the cell and the generation that occupies it" {
    const h = encodeHandle(1, 0);
    try std.testing.expect(h > 0);
    const parts = decodeHandle(h).?;
    try std.testing.expectEqual(@as(u64, 1), parts.generation);
    try std.testing.expectEqual(@as(usize, 0), parts.index);

    // The last cell and the last generation still round-trip, and still leave
    // the sign bit clear.
    const last = encodeHandle(MAX_GENERATION - 1, MAX_ROUTERS - 1);
    try std.testing.expect(last > 0);
    const last_parts = decodeHandle(last).?;
    try std.testing.expectEqual(MAX_GENERATION - 1, last_parts.generation);
    try std.testing.expectEqual(MAX_ROUTERS - 1, last_parts.index);

    // Nothing decodes to a cell outside the table, however large the handle,
    // and nothing that was never issued decodes at all.
    try std.testing.expect(decodeHandle(std.math.maxInt(c_long)).?.index < MAX_ROUTERS);
    try std.testing.expect(decodeHandle(0) == null);
    try std.testing.expect(decodeHandle(-1) == null);
    try std.testing.expect(decodeHandle(std.math.minInt(c_long)) == null);
}

test "a cell answers only the handle whose generation still occupies it" {
    const box = try allocator.create(RouterBox);
    box.* = .{ .generation = 4242, .router = try router_mod.Router.init(allocator) };
    defer {
        box.router.deinit();
        allocator.destroy(box);
    }
    // The last cell, so that a router a neighbouring test created is untouched.
    const index = MAX_ROUTERS - 1;
    @atomicStore(?*RouterBox, &registry[index], box, .release);
    defer @atomicStore(?*RouterBox, &registry[index], null, .release);

    const live = decodeHandle(encodeHandle(4242, index)).?;
    const found = @atomicLoad(?*RouterBox, &registry[live.index], .seq_cst).?;
    try std.testing.expectEqual(live.generation, found.generation);

    // The same cell, a generation that has been freed: the box is there, and it
    // is not this handle's.
    const stale = decodeHandle(encodeHandle(4241, index)).?;
    const stale_found = @atomicLoad(?*RouterBox, &registry[stale.index], .seq_cst).?;
    try std.testing.expect(stale_found.generation != stale.generation);
}
