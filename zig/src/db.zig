// db.zig — Zig-native Postgres via pg.zig
// Zero-Python CRUD: HTTP request → dhi validate → pg.zig query → JSON response
// No GIL acquired at any point.

const std = @import("std");
const pg = @import("pg");
const py = @import("py.zig");
const c = py.c;
const router_mod = @import("router.zig");
const dhi = @import("dhi_validator.zig");
const json_parser = @import("json_parser.zig");
const json_writer = @import("json_writer.zig");
const time_ops = @import("time_ops.zig");
// The PG-binary → canonical-text renderers, one per type, owned by the pg
// module so the auto-CRUD writer (pg/result.zig) reaches the same functions the
// object path and `_db_query_json` here do.
const pg_render = pg.types.render;
// `_Py_SetImmortal`, for the process-lifetime callables the decode path calls
// once per value. See lifetime.zig for what the runtime does with one.
const lifetime = @import("lifetime.zig");
const pynames = @import("names.zig");
const conn_url = @import("dsn.zig");
const metrics = @import("metrics_py.zig");
const server = @import("server.zig");
const reader_epoch = @import("reader_epoch.zig");

// Shared allocator authority: c_allocator in production, or the safety-checking
// SafeAllocator under -Dheap-safety=true. The pool created here passes this
// allocator into pg.Pool.init, so every connection/pool/result allocation flows
// through it — giving the safety build double-free / UAF / OOB detection over
// the whole pg path.
const allocator = @import("heap.zig").gpa;

// Debug tracing for pool/connection lifecycle.
// Enabled in Debug builds, compiled out in Release.
const TRACE = @import("builtin").optimize == .debug;

fn trace(comptime fmt: []const u8, args: anytype) void {
    if (TRACE) {
        std.debug.print("[HYPER] " ++ fmt ++ "\n", args);
    }
}

// ── The driver's waits run detached ──────────────────────────────────────────
//
// On free-threaded CPython a stop-the-world pause — every garbage collection,
// `sys._clear_type_cache`, closing an event loop — proceeds only once every
// ATTACHED thread has reached a safe point. A thread parked in a socket read
// inside this driver never reaches one: one request waiting on a row lock, and
// any collection on another thread, stalled every thread in the process until
// that query returned.
//
// The driver (pg/blocking.zig) wraps every wait it makes — socket read and
// write, connect with its name lookup, the pool's wait for a connection, the
// catalogue read under its lock, backoff sleeps, the reconnect thread's join —
// in a blocking section, and this is what a section does here: detach the
// calling thread's Python thread state for the wait and reattach it after. The
// sections sit at the waits themselves, not around whole entry points, because
// the driver calls back into Python between waits of one statement (a sequence
// parameter bound to a json column is serialised by the Python JSON writer
// after the server has described the parameter types) and the row loops build
// Python objects between the reads of a streamed result. Inside a section only
// the syscall and this driver's own buffers are touched; an error is an errno
// or a Zig error, raised as a Python exception by the entry point after the
// thread is attached again.
//
// A thread with no attached state — a server worker answering a native route,
// the LISTEN thread between callbacks, the name-lookup and reconnect threads —
// passes through a section untouched, and so does a section nested inside
// another: `release` answers null when there is nothing attached, so the thread
// state is saved once and restored once however deep the waits go.
pub const pg_blocking_host = struct {
    pub inline fn release() ?*anyopaque {
        if (py.PyThreadState_GetUnchecked() == null) return null;
        const saved = py.PyEval_SaveThread();
        if (@import("builtin").optimize.runtimeSafety()) std.debug.assert(py.PyThreadState_GetUnchecked() == null);
        return saved;
    }

    pub inline fn reacquire(saved: ?*anyopaque) void {
        // Nothing inside the section attached the thread behind its back.
        if (@import("builtin").optimize.runtimeSafety()) std.debug.assert(py.PyThreadState_GetUnchecked() == null);
        // The pg driver carries the token opaquely (it knows no Python); it is
        // the thread state release() returned above.
        py.PyEval_RestoreThread(@ptrCast(@alignCast(saved)));
    }

    pub inline fn holding() bool {
        return py.PyThreadState_GetUnchecked() != null;
    }
};

comptime {
    // The extension's root declares the host (main.zig); a build of it that
    // lost the declaration would put every wait back on an attached thread
    // without a word. Test builds root at the test runner and run the driver
    // with no interpreter, so they carry none.
    if (!@import("builtin").is_test and !pg.blocking.has_host)
        @compileError("the extension root must declare pg_blocking_host (db.zig) so the driver's waits run detached");
}

// ── Types ────────────────────────────────────────────────────────────────────

pub const DbOp = enum(u8) { select_one, select_list, insert, delete, custom_query, custom_query_single };

pub const DbRouteEntry = struct {
    op: DbOp,
    /// The pool this route answers from, decided at registration.
    ///
    /// A route used to acquire from whichever pool Python had configured LAST,
    /// which in a multi-database app is not a property of the route at all. It
    /// is carried here because "which database does this URL read" is decided
    /// where the route is declared, by the caller who knows, and can then never
    /// be changed by another pool being opened somewhere else. -1 keeps
    /// `acquireConnByHandle`'s fallback for a single-pool app.
    pool_handle: i64,
    table: []const u8,
    columns: []const []const u8,
    pk_column: ?[]const u8,
    pk_param: ?[]const u8,
    select_sql: []const u8,
    insert_sql: []const u8,
    delete_sql: []const u8,
    custom_sql: []const u8,
    param_names: []const []const u8,
    cache_name: ?[]const u8, // prepared statement cache name (skips Parse on repeat queries)
    schema: ?dhi.ModelSchema,

    /// Give up every allocation this entry owns.
    ///
    /// A db route entry is entirely heap: the table name, one string per
    /// column plus the array holding them, the pk column and parameter names,
    /// the four SQL strings the builders render at registration time, the
    /// prepared-statement cache name, and any parsed schema. All of it is made
    /// with this module's allocator in `buildDbRouteEntry`, so all of it comes
    /// back here — nothing in the entry is borrowed from Python or shared with
    /// another entry.
    ///
    /// An op's unused SQL slots are empty slices, and freeing an empty slice
    /// is a no-op, so they need no separate handling.
    pub fn deinit(self: DbRouteEntry) void {
        allocator.free(self.table);
        for (self.columns) |col| allocator.free(col);
        allocator.free(self.columns);
        if (self.pk_column) |v| allocator.free(v);
        if (self.pk_param) |v| allocator.free(v);
        allocator.free(self.select_sql);
        allocator.free(self.insert_sql);
        allocator.free(self.delete_sql);
        allocator.free(self.custom_sql);
        for (self.param_names) |pn| allocator.free(pn);
        allocator.free(self.param_names);
        if (self.cache_name) |v| allocator.free(v);
        if (self.schema) |s| dhi.deinitSchema(allocator, s);
    }
};

// ── Pool registry: multiple independent pools, each owned by a connection ────
// Each PgZigConnection gets its own pool via _db_configure → handle.
// This prevents one connection's lifecycle from destroying another's pool.

// Pool registry — grows as needed up to MAX_POOL_INDEX entries.
//
// Handles are versioned. An entry is reused by the next _db_configure the
// moment its pool is closed, so a handle that named only the index would,
// once stale, name the NEXT pool at that index: a Python object still holding
// the closed pool's handle would run its queries against whatever database
// was opened next, a second close of the same handle would close somebody
// else's pool, and a thread-owned slot still recorded against the closed pool
// (its owner was mid-query when the close ran, so the reaper left it) would
// be counted as one of the new pool's connections, refusing the new pool's
// callers as undersized when it is not. Every entry therefore carries a
// generation, bumped on every close, and the handle carries index +
// generation: handle = generation << POOL_INDEX_BITS | index. A handle names
// a pool only while its entry holds a pool at exactly the handle's
// generation. The first pool at each index is generation 0, so its handle is
// the index itself.
const POOL_INDEX_BITS = 20;
/// Registry capacity: a million simultaneously open pools. `_db_configure`
/// refuses by name past it rather than produce a handle whose index bits
/// would overflow into the generation.
const MAX_POOL_INDEX: usize = 1 << POOL_INDEX_BITS;
/// Generation width: handle = gen << 20 | index < 2^62 — non-negative
/// (disjoint from -1 and the pinned space below it) and inside the i64 / C
/// long the FFI passes. The generation wraps modulo 2^42: a stale handle could
/// alias its index's occupant only if that one index were closed and reopened
/// exactly a multiple of 2^42 times in between.
const POOL_GEN_BITS = 42;
const POOL_GEN_MASK: u64 = (1 << POOL_GEN_BITS) - 1;
const POOL_HANDLE_LIMIT: u64 = 1 << (POOL_GEN_BITS + POOL_INDEX_BITS);

const PoolEntry = struct {
    pool: ?*pg.Pool,
    // The generation the entry's current (or next) pool is issued under.
    gen: u64,
};

/// A decoded pool handle: the registry index it names and the generation it
/// was issued under.
const PoolRef = struct {
    index: usize,
    gen: u64,
};

var pool_registry: std.ArrayList(PoolEntry) = .empty;
var pool_registry_mutex: py.Mutex = .{};

fn poolHandleOf(ref: PoolRef) i64 {
    const payload: u64 = ((ref.gen & POOL_GEN_MASK) << POOL_INDEX_BITS) | @as(u64, ref.index);
    // checked: payload < 2^62, far inside i64.
    return @intCast(payload);
}

/// The index and generation a pool handle names, or null when the value is
/// not a pool handle at all (-1, a pinned handle, past the encoding).
fn poolRefOf(handle: i64) ?PoolRef {
    if (handle < 0) return null;
    // checked: handle >= 0, so it fits u64.
    const payload: u64 = @intCast(handle);
    if (payload >= POOL_HANDLE_LIMIT) return null;
    return .{
        // checked: masked to MAX_POOL_INDEX - 1, which fits usize.
        .index = @intCast(payload & (MAX_POOL_INDEX - 1)),
        .gen = payload >> POOL_INDEX_BITS,
    };
}

/// The pool `handle` names while it is open, or null. Caller holds
/// pool_registry_mutex.
fn registryLookupLocked(handle: i64) ?*pg.Pool {
    const ref = poolRefOf(handle) orelse return null;
    if (ref.index >= pool_registry.items.len) return null;
    const entry = &pool_registry.items[ref.index];
    if (entry.gen != ref.gen) return null;
    return entry.pool;
}

/// Put `pool` in the first free entry (or a new one) and return the handle it
/// is issued under, or null when the registry is full or cannot grow. Caller
/// holds pool_registry_mutex.
fn registryInsertLocked(pool: *pg.Pool) ?i64 {
    for (pool_registry.items, 0..) |*entry, i| {
        if (entry.pool == null) {
            entry.pool = pool;
            return poolHandleOf(.{ .index = i, .gen = entry.gen });
        }
    }
    if (pool_registry.items.len >= MAX_POOL_INDEX) return null;
    pool_registry.append(allocator, .{ .pool = pool, .gen = 0 }) catch return null;
    return poolHandleOf(.{ .index = pool_registry.items.len - 1, .gen = 0 });
}

/// Detach the pool `handle` names from its entry and advance the entry's
/// generation, so the handle — and every copy of it — names nothing from here
/// on, even once the index holds a new pool. A handle that names no open pool
/// (already closed, never issued) detaches nothing: a second close of a closed
/// pool's handle leaves the index's next pool alone. Caller holds
/// pool_registry_mutex.
fn registryDetachLocked(handle: i64) ?*pg.Pool {
    const pool = registryLookupLocked(handle) orelse return null;
    // checked: registryLookupLocked answered, so the handle decodes to an
    // index inside the registry.
    const entry = &pool_registry.items[poolRefOf(handle).?.index];
    entry.pool = null;
    entry.gen = (entry.gen + 1) & POOL_GEN_MASK;
    return pool;
}

/// What a pool handle names: an open pool, a pool that has since been closed
/// (its entry has moved past the handle's generation), or nothing ever issued.
const PoolHandleState = enum { open, closed, never_issued };

fn poolHandleStateLocked(handle: i64) PoolHandleState {
    const ref = poolRefOf(handle) orelse return .never_issued;
    if (ref.index >= pool_registry.items.len) return .never_issued;
    const entry = &pool_registry.items[ref.index];
    if (entry.gen == ref.gen) return if (entry.pool != null) .open else .never_issued;
    // An entry's generation only moves forward, one close at a time, so a
    // handle behind it was issued and then closed.
    return if (ref.gen < entry.gen) .closed else .never_issued;
}

/// Raise, by name, that pool `handle` resolved to no pool because that pool
/// has been closed — so its holder learns its pool is gone rather than being
/// served from, or refused by, whatever pool now has its index. A handle that
/// never named a pool is left to the caller's own "no connection" message.
/// Only on a thread holding a Python thread state (a native route's worker
/// answers its own 503), and only when nothing more specific was raised.
fn setNoPoolError(handle: i64) void {
    if (py.PyThreadState_GetUnchecked() == null) return;
    if (c.PyErr_Occurred() != null) return;
    const state = blk: {
        pool_registry_mutex.lock();
        defer pool_registry_mutex.unlock();
        break :blk poolHandleStateLocked(handle);
    };
    if (state != .closed) return;
    py.setDbError(
        SQLSTATE_NO_CONNECTION,
        "",
        "PoolClosed: pool handle {d} names a connection pool that has been closed",
        .{handle},
    );
}

// The pool handle Python configured LAST. REPORTING ONLY: it appears in
// `_db_pool_stats` as `active_handle` and nothing resolves a connection by it.
// Nothing decides a route by it either — a native auto-CRUD route carries the
// handle it was REGISTERED with, because in a multi-database app "whichever
// pool was configured last" is not a property of the route and is not what the
// declaration asked for.
// A2#2: read/written cross-thread (Python C API writers vs native worker-thread
// readers under GIL-off). Always accessed via @atomicLoad/@atomicStore with
// acquire/release so the reported handle is at least coherent (no torn i64).
var active_pool_handle: i64 = -1;

/// SINGLE AUTHORITY for turning a pool handle into a usable *Pool.
///
/// Every acquire names its pool, and this resolves that name and nothing else.
/// It used to accept a `fallback_to_active` mode that answered a handle naming
/// no pool with the last-configured pool, or failing that the first registered
/// one — which meant -1 was a usable handle whose meaning was "whichever
/// database this process happened to open most recently". That is never what a
/// caller wanted and it was not free: a connection resolved that way does not
/// match any thread-owned slot, so every request checks a connection out of the
/// pool afresh and none of them come back through a slot. Under the pool
/// discipline check that produced forty connections in use against sixteen
/// thread slots, nine acquire timeouts and nine 500s. A handle that names no
/// pool is now no pool.
///
/// Resolves under pool_registry_mutex and returns the pool with a strong
/// reference already taken — a concurrent _db_close_pool can detach it from
/// the registry but cannot free it until the caller drops the reference with
/// pool.unref(). Every native op that dereferences a registry pool MUST go
/// through here: a raw registry read escaping the mutex is exactly the
/// close-vs-in-flight-op use-after-free this closes.
fn retainPoolByHandle(handle: i64) ?*pg.Pool {
    pool_registry_mutex.lock();
    defer pool_registry_mutex.unlock();
    const pool = registryLookupLocked(handle) orelse return null;
    pool.retain();
    return pool;
}

/// Registry slot count for diagnostics — the only safe way to read
/// pool_registry.items.len outside the mutex (append may reallocate it).
fn registeredPoolCount() usize {
    pool_registry_mutex.lock();
    defer pool_registry_mutex.unlock();
    return pool_registry.items.len;
}

// Boxed: the dispatch map hands this pointer to the request that matched, which
// is still dereferencing it long after the table-read window closes. A map value
// would move under the next rehash; a box does not.
var db_routes_map: ?std.StringHashMap(*DbRouteEntry) = null;

// ── Production-ready DB cache: TTL, per-table invalidation, thread-safe, LRU ─

const CacheEntry = struct {
    body: []const u8,
    table: []const u8, // which table this entry belongs to (for targeted invalidation)
    created_at: i64, // timestamp in seconds
};

const DB_CACHE_MAX: usize = 10_000;
const DB_CACHE_MAX_BYTES: usize = 128 * 1024 * 1024; // 128 MB total size limit
var db_cache_enabled: bool = true;
var db_cache_ttl: i64 = 30; // default 30 second TTL
var db_cache: ?std.StringHashMap(CacheEntry) = null;
var db_cache_count: usize = 0;
var db_cache_total_bytes: usize = 0; // total body bytes across all entries
var db_cache_mutex: py.Mutex = .{};

// Last query column metadata — per-thread storage.
// Each thread has its own last_columns to avoid data races under free-threading.
// _db_query returns rows directly; columns retrieved via _db_get_last_columns().
threadlocal var last_columns: ?*c.PyObject = null;

// Set during module finalization to prevent Py_DecRef on already-freed objects.
// During interpreter shutdown, Python may free objects before Zig threads
// clean up their threadlocal references. Once this flag is set, all code
// paths that would decref threadlocal Python objects skip the decref.
var module_shutting_down: std.atomic.Value(bool) = std.atomic.Value(bool).init(false);

/// Called from module_free (main.zig) during interpreter finalization.
/// Abandons all Python object references without decref — the process is
/// exiting and Python's object allocator may already be torn down.
/// This prevents SIGABRT from Py_DecRef on freed objects.
pub fn module_cleanup() void {
    module_shutting_down.store(true, .release);

    // Stop all multiplexed LISTEN/NOTIFY listener threads before tearing down
    // Python state. Each thread checks `running` and exits within one read
    // timeout (MUX_READ_TIMEOUT_MS). We do NOT join here — a thread may be in
    // a reconnect backoff or a network read, and blocking module_free() would
    // hang Python finalization. The Py_DecRef guard (module_shutting_down
    // check) in the listener cleanup path prevents use-after-free regardless.
    mux_mutex.lock();
    var mux_it = mux_listeners.valueIterator();
    while (mux_it.next()) |mlp| {
        @atomicStore(bool, &mlp.*.running, false, .release);
    }
    mux_mutex.unlock();

    // Null out this thread's last_columns without decref
    last_columns = null;

    // Clear column cache entries without decref (objects may be freed already)
    column_cache_mutex.lockDetaching();
    if (column_cache) |*cc| {
        cc.clearAndFree();
    }
    column_cache_mutex.unlock();

    // Clear interned key cache without decref
    if (interned_key_cache) |*ikc| {
        var it = ikc.iterator();
        while (it.next()) |entry| {
            allocator.free(entry.value_ptr.keys[0..entry.value_ptr.count]);
        }
        ikc.clearAndFree();
    }
}

// Column metadata cache: SQL text hash → Python list of column names.
// Most ORM queries repeat the same SQL — this avoids rebuilding the column
// list after the first execution. Uses FNV-1a hash of SQL text as key.
// THREAD SAFETY: protected by column_cache_mutex. Required because
// Python 3.14t free-threaded mode has real OS threads competing concurrently.
// Its holders build and release Python objects under it (column tuples,
// interned keys), so it is always taken with `lockDetaching`, never `lock`: a
// holder can stop at a safe point with it held, and a waiter must not be an
// attached thread a stop-the-world pause then waits on.
// SIZE BOUND: evicts all entries when exceeding COLUMN_CACHE_MAX to prevent
// unbounded memory growth. Column lists are cheap to rebuild from query results.
const COLUMN_CACHE_MAX: usize = 4096;
var column_cache: ?std.AutoHashMap(u64, *c.PyObject) = null;
var column_cache_mutex: py.Mutex = .{};

/// Interned column key cache: SQL hash → array of interned PyUnicode* column name objects.
/// Pre-interned strings are identity-comparable and immortal — used as dict keys for
/// zero-alloc per-row dict construction in db_query_dicts.
const InternedKeys = struct {
    keys: []*c.PyObject, // allocator-owned array of interned PyUnicode*
    count: usize,
};
var interned_key_cache: ?std.AutoHashMap(u64, InternedKeys) = null;

fn getInternedKeyCache() *std.AutoHashMap(u64, InternedKeys) {
    if (interned_key_cache) |*ikc| return ikc;
    interned_key_cache = std.AutoHashMap(u64, InternedKeys).init(allocator);
    return &interned_key_cache.?;
}

// ── Reclaiming key arrays a reader may still be rendering from ─────────────
//
// Two query paths look their column keys up under column_cache_mutex and then
// USE them after releasing it, for as long as the rows take to arrive and be
// built: `_db_query_json` writes every row's keys from the cached JSON key
// fragments, and `_db_query_dicts` without a registry handle inserts every
// row's values under the cached interned-key array. The lookup cannot hold the
// mutex for that long — it is one mutex for every thread in the process and the
// rows come off a socket — so the entry a thread renders from can be evicted by
// another thread while it is still being read: the cache emptied because it was
// full, an entry replaced because the statement's columns changed, or dropped
// after a cached-plan error. Freeing it there handed the reader freed memory;
// the allocator writes its own bookkeeping into a freed block, so the document
// went out with a key that was part pointer, or with another statement's key.
//
// An evicted entry is therefore RETIRED, not freed: `ColumnKeyEpoch` records
// which readers were inside a window when it was unpublished, and frees it once
// each of them has left. A reader's window is one read-modify-write on a cache
// line no other thread writes, entering and leaving, and nothing ever waits on
// it — no writer here claims the table exclusively; eviction stays under the
// mutex it was always under, and reclamation runs from the eviction paths.
//
// Why reclamation and not "never free": what fills this cache is the set of
// distinct SQL texts a process runs, which is not bounded — a process that
// builds SQL with literal values in it evicts the whole cache every
// COLUMN_CACHE_MAX statements for as long as it runs. Keeping every retired
// entry would be a leak of exactly that rate.
const column_key_epoch_config: reader_epoch.Config = .{
    .name = "column key caches",
    // bounded: the same pool size the route table and the router bridge use — above
    // the process's dispatching thread count, and a thread past it shares a slot,
    // which the census makes correct.
    .slots = 512,
    // Nothing here waits for the windows to drain, so there is no wait to detach
    // the thread state around.
    .detach_for_wait = false,
    // The keys are used only inside the window that looked them up.
    .borrow_outlives_window = false,
};
const ColumnKeyEpoch = reader_epoch.ReaderEpoch(column_key_epoch_config);

/// Evicted key arrays of either cache, freed together once no reader that could
/// have looked any of them up is still inside its window.
const RetiredColumnKeys = struct {
    json: []JsonKeyFragments,
    interned: []InternedKeys,

    fn free(ctx: *anyopaque) void {
        const self: *RetiredColumnKeys = @ptrCast(@alignCast(ctx));
        for (self.json) |entry| freeJsonKeyFragments(entry);
        allocator.free(self.json);
        for (self.interned) |entry| freeInternedKeys(entry);
        allocator.free(self.interned);
        allocator.destroy(self);
    }
};

/// Release one interned-key array and its references. Reclamation runs on a
/// query path, so the thread has its Python thread state.
fn freeInternedKeys(entry: InternedKeys) void {
    for (entry.keys) |k| c.Py_DecRef(k);
    allocator.free(entry.keys);
}

/// Hand evicted entries over to be freed once every reader that could be
/// rendering from them has left its window, then free whatever earlier
/// retirements have come due. Takes ownership of both slices, which may be
/// empty. Caller holds column_cache_mutex and has already removed every entry
/// from its map, so no reader arriving from here on can find one.
///
/// If the retirement itself cannot be recorded the entries are stranded, never
/// freed early: a live reader may be inside any of them.
fn retireColumnKeys(json: []JsonKeyFragments, interned: []InternedKeys) void {
    if (json.len > 0 or interned.len > 0) {
        if (allocator.create(RetiredColumnKeys)) |box| {
            box.* = .{ .json = json, .interned = interned };
            if (!ColumnKeyEpoch.retire(box, RetiredColumnKeys.free)) allocator.destroy(box);
        } else |_| {}
    }
    ColumnKeyEpoch.reclaim();
}

/// Retire one JSON key entry.
fn retireJsonKeys(entry: JsonKeyFragments) void {
    const one = allocator.alloc(JsonKeyFragments, 1) catch return; // stranded, see retireColumnKeys
    one[0] = entry;
    retireColumnKeys(one, &.{});
}

/// Retire one interned-key array.
fn retireInternedKeys(entry: InternedKeys) void {
    const one = allocator.alloc(InternedKeys, 1) catch return; // stranded, see retireColumnKeys
    one[0] = entry;
    retireColumnKeys(&.{}, one);
}

/// Empty a full cache: every entry is retired in one batch and the map starts
/// over. Entries whose batch cannot be allocated are stranded.
fn retireAllEntries(comptime V: type, map: *std.AutoHashMap(u64, V)) void {
    if (allocator.alloc(V, map.count())) |batch| {
        var it = map.valueIterator();
        var i: usize = 0;
        while (it.next()) |v| : (i += 1) batch[i] = v.*;
        map.clearAndFree();
        if (V == JsonKeyFragments) retireColumnKeys(batch, &.{}) else retireColumnKeys(&.{}, batch);
    } else |_| {
        // No room to record the batch: the entries are stranded, never freed
        // under a reader that may still be inside one.
        map.clearAndFree();
    }
}

/// Get or create interned column key objects for a query result.
/// Caller MUST hold column_cache_mutex. Null means no keys, with the query's
/// error set: a name that cannot become a Python string is raised through
/// `raiseColumnMetadataFailure` with the failed call's exception as context.
fn getOrCreateInternedKeys(sql_hash: u64, col_names: [][]const u8, oids: []const i32) ?InternedKeys {
    const ikc = getInternedKeyCache();
    if (ikc.get(sql_hash)) |existing| {
        // Stale-shape guard: verify the cached entry matches the result's
        // column set EXACTLY — both count and names. Catches:
        //   * ALTER TABLE ADD/DROP COLUMN (count changes)
        //   * DROP TABLE + CREATE TABLE with different columns (same count,
        //     different names — same SQL hash because the query text is
        //     identical, e.g. "SELECT * FROM t WHERE id = $1")
        if (existing.count == col_names.len) {
            var all_match = true;
            for (col_names, 0..) |name, i| {
                // Compare the interned PyUnicode against the Zig column name bytes.
                var py_len: c.Py_ssize_t = 0;
                const py_ptr = c.PyUnicode_AsUTF8AndSize(existing.keys[i], &py_len);
                // checked: PyUnicode_AsUTF8AndSize writes a non-negative length beside the pointer it
                // returns, or returns null — which the same condition tests first.
                if (py_ptr == null or @as(usize, @intCast(py_len)) != name.len or
                    // checked: the same non-negative length, tested against the column name's own length on
                    // the line above before either slice is read.
                    !std.mem.eql(u8, py_ptr[0..@intCast(py_len)], name))
                {
                    all_match = false;
                    break;
                }
            }
            if (all_match) return existing;
        }
        // Stale — evict. Retired, not freed: a dict query that looked this
        // array up may still be building rows with it.
        _ = ikc.remove(sql_hash);
        retireInternedKeys(existing);
    }

    const col_count = col_names.len;
    if (col_count == 0) {
        py.setError("Failed to intern column keys: the result has no columns", .{});
        return null;
    }

    const keys = allocator.alloc(*c.PyObject, col_count) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    for (col_names, 0..) |name, i| {
        // Create PyUnicode from Zig slice (not null-terminated), then intern it
        // checked: a PostgreSQL column name is at most NAMEDATALEN-1 bytes, and a usize length that
        // small converts exactly to the Py_ssize_t this call takes.
        var str_obj = c.PyUnicode_FromStringAndSize(name.ptr, @intCast(name.len)) orelse {
            // Cleanup already-created keys
            for (keys[0..i]) |k| c.Py_DecRef(k);
            allocator.free(keys);
            raiseColumnMetadataFailure(i, columnOid(oids, i));
            return null;
        };
        // InternInPlace replaces str_obj with an interned version (may be same object)
        c.PyUnicode_InternInPlace(&str_obj);
        keys[i] = str_obj;
    }

    const entry = InternedKeys{ .keys = keys, .count = col_count };
    // Evict all when full (same policy as column_cache), through retirement.
    if (ikc.count() >= COLUMN_CACHE_MAX) retireAllEntries(InternedKeys, ikc);
    ikc.put(sql_hash, entry) catch {
        for (keys) |k| c.Py_DecRef(k);
        allocator.free(keys);
        _ = c.PyErr_NoMemory();
        return null;
    };
    return entry;
}

/// Get the column metadata cache. Caller MUST hold column_cache_mutex.
fn getColumnCache() *std.AutoHashMap(u64, *c.PyObject) {
    if (column_cache) |*cc| return cc;
    column_cache = std.AutoHashMap(u64, *c.PyObject).init(allocator);
    return &column_cache.?;
}

fn hashSql(sql: []const u8) u64 {
    return std.hash.Fnv1a_64.hash(sql);
}

// ── Lock-free query registry (Workstream 4, #1) ────────────────────────────
// The thread-owned-connection design (acquireConnByHandle fast path) means
// parallel queries never contend on the pool — yet db_query_dicts still took
// prep_stmt_mutex (getPreparedName: hash SQL + HashMap lookup) AND
// column_cache_mutex (getOrCreateInternedKeys) on EVERY call. Under true
// free-threaded parallelism (no GIL) those two process-global mutexes
// reserialized the entire hot path.
//
// The registry gives each distinct compiled SQL an integer handle, allocated
// once by _db_register_query and cached on the Python side (per compiled
// query). A handle indexes a FIXED, pointer-stable slot array, so the steady
// state is fully lock-free AND hash-free: the prepared-statement name and the
// interned dict-key array are each published once (release store) and
// thereafter loaded (acquire) with no mutex and no SQL re-hash.
//
// Correctness under free-threading:
//   * The slot array never reallocates (fixed size) → indexing is race-free;
//     a slot is only reachable after _db_register_query returns its index.
//   * prep_name bytes are registry-OWNED (never shared with / freed by the
//     prep_stmt_cache eviction), written before prep_ready is published
//     (release); a reader observing prep_ready==true (acquire) sees the name.
//   * RegKeys is heap-allocated, fully initialized (own ref per interned
//     key), then its pointer is published (release). Readers load (acquire)
//     an immutable, never-mutated RegKeys. A schema change bumps registry_gen
//     (via invalidateColumnCaches); a reader whose RegKeys.gen != registry_gen
//     (or whose column count differs) falls back to the locked populate path,
//     which republishes. Superseded RegKeys are intentionally leaked — bounded
//     by (distinct query shapes × rare schema changes) — to avoid unsound
//     cross-thread reclamation; they are never freed while a reader may hold
//     the pointer.
const MAX_REGISTERED_QUERIES: usize = 4096;

const RegKeys = struct {
    keys: []*c.PyObject, // registry-owned interned PyUnicode* array (own ref each)
    count: usize,
    gen: u64, // registry_gen snapshot at publish time
};

const QuerySlot = struct {
    // Atomic so the SQL hash a slot was registered under can be read lock-free
    // by regGetKeys / the handle-verification in db_query_dicts. Written once
    // (under registry_mutex) before the slot's index is published to Python,
    // so a monotonic load pairs with the acquire load of registry_count that
    // gates every use — this atomic just removes any doubt about the field.
    sql_hash: std.atomic.Value(u64) = std.atomic.Value(u64).init(0),
    prep_ready: std.atomic.Value(bool) = std.atomic.Value(bool).init(false),
    prep_name: []const u8 = "",
    keys: std.atomic.Value(?*RegKeys) = std.atomic.Value(?*RegKeys).init(null),
};

// bounded: MAX_REGISTERED_QUERIES slots; registration refuses past that count rather than
// growing this table, and every read indexes it below the published count.
var query_registry: [MAX_REGISTERED_QUERIES]QuerySlot = @splat(.{});
var registry_count: std.atomic.Value(usize) = std.atomic.Value(usize).init(0);
var registry_mutex: py.Mutex = .{};
var registry_index: ?std.AutoHashMap(u64, usize) = null; // sql_hash → slot index (dedup)
var registry_gen: std.atomic.Value(u64) = std.atomic.Value(u64).init(1);

fn getRegistryIndex() *std.AutoHashMap(u64, usize) {
    if (registry_index) |*m| return m;
    registry_index = std.AutoHashMap(u64, usize).init(allocator);
    return &registry_index.?;
}

/// Allocate (or return existing) a registry handle for a SQL string.
/// One-time, mutex-guarded — Python caches the returned handle per query so
/// this is not on the hot path. Returns -1 if the registry is full (caller
/// then falls back to the locked getPreparedName/getOrCreateInternedKeys path).
fn registerQuery(sql: []const u8) i64 {
    const hash = hashSql(sql);
    registry_mutex.lock();
    defer registry_mutex.unlock();
    const idx_map = getRegistryIndex();
    if (idx_map.get(hash)) |existing| return @intCast(existing);
    const idx = registry_count.load(.monotonic);
    if (idx >= MAX_REGISTERED_QUERIES) return -1;
    query_registry[idx].sql_hash.store(hash, .monotonic);
    idx_map.put(hash, idx) catch return -1;
    // Publish the new count last — the slot is fully set up above.
    registry_count.store(idx + 1, .release);
    return @intCast(idx);
}

/// Prepared-statement name for a registered query. Lock-free once published.
/// The name is registry-owned (unique, stable, never evicted) so pinning it
/// is safe even though the shared prep_stmt_cache may evict its own entries.
fn regGetPrepName(idx: usize) ?[]const u8 {
    const slot = &query_registry[idx];
    if (slot.prep_ready.load(.acquire)) return slot.prep_name; // steady state (lock-free)
    // First execution for this handle: mint a dedicated, stable name. Guarded
    // by double-checked locking so the non-atomic `prep_name` slice (ptr+len)
    // is written by exactly ONE thread — two threads first-executing the same
    // new query concurrently must not race on that two-word write.
    registry_mutex.lock();
    defer registry_mutex.unlock();
    if (slot.prep_ready.load(.acquire)) return slot.prep_name; // recheck under lock
    const counter = prep_stmt_counter.fetchAdd(1, .monotonic);
    const owned = allocator.print("hd_{d}", .{counter}) catch return null;
    slot.prep_name = owned;
    slot.prep_ready.store(true, .release); // publish after the name is written
    return owned;
}

/// True iff every interned key already matches the corresponding result column
/// name. Lock-free byte comparison of each interned PyUnicode against the Zig
/// column-name slice — same equality test the locked getOrCreateInternedKeys
/// stale-shape guard performs, hoisted so the registry fast path can reject a
/// same-count/different-names cache entry without taking column_cache_mutex.
fn regKeysMatch(keys: []*c.PyObject, col_names: [][]const u8) bool {
    for (col_names, 0..) |name, i| {
        var py_len: c.Py_ssize_t = 0;
        const py_ptr = c.PyUnicode_AsUTF8AndSize(keys[i], &py_len);
        // checked: PyUnicode_AsUTF8AndSize writes a non-negative length beside the pointer it
        // returns, or returns null — which the same condition tests first.
        if (py_ptr == null or @as(usize, @intCast(py_len)) != name.len or
            // checked: the same non-negative length, tested against the column name's own length on
            // the line above before either slice is read.
            !std.mem.eql(u8, py_ptr[0..@intCast(py_len)], name))
            return false;
    }
    return true;
}

/// Interned dict-key array for a registered query. Lock-free once published
/// and current (gen + column-count + column-name match). Returns a slice into
/// registry-owned (never-freed) memory, safe to read from the row loop without a lock.
/// Null means no keys, with the query's error set.
fn regGetKeys(idx: usize, col_names: [][]const u8, oids: []const i32) ?[]*c.PyObject {
    const slot = &query_registry[idx];
    const gen = registry_gen.load(.acquire);
    if (slot.keys.load(.acquire)) |rk| {
        // Steady state stays lock-free (no mutex, no SQL re-hash) but MUST still
        // verify the cached keys match the result's column NAMES, not just the
        // count. A cross-connection DROP TABLE + CREATE TABLE with the same column
        // COUNT but different NAMES (identical SQL text → identical registry
        // handle) does NOT raise a server cached-plan error, so registry_gen is
        // never bumped — a count-only check would hand back stale keys (e.g.
        // ["id","val"] for a table now shaped ["id","a"]). This mirrors the
        // stale-shape guard in the locked getOrCreateInternedKeys path.
        if (rk.gen == gen and rk.count == col_names.len and regKeysMatch(rk.keys, col_names))
            return rk.keys; // steady state
    }
    // Populate: build a registry-owned interned-key array under the shared
    // lock (reusing getOrCreateInternedKeys for the stale-shape check), then
    // publish. Old RegKeys (if any) is intentionally leaked.
    const sql_hash = slot.sql_hash.load(.monotonic);
    column_cache_mutex.lockDetaching();
    const interned = getOrCreateInternedKeys(sql_hash, col_names, oids) orelse {
        column_cache_mutex.unlock();
        return null;
    };
    const new_keys = allocator.alloc(*c.PyObject, interned.count) catch {
        column_cache_mutex.unlock();
        _ = c.PyErr_NoMemory();
        return null;
    };
    for (0..interned.count) |i| {
        new_keys[i] = interned.keys[i];
        c.Py_IncRef(interned.keys[i]); // registry holds its own ref → never dangles
    }
    column_cache_mutex.unlock();
    const rk = allocator.create(RegKeys) catch {
        for (new_keys) |k| c.Py_DecRef(k);
        allocator.free(new_keys);
        _ = c.PyErr_NoMemory();
        return null;
    };
    rk.* = .{ .keys = new_keys, .count = interned.count, .gen = gen };
    slot.keys.store(rk, .release); // publish; any superseded RegKeys is leaked
    return rk.keys;
}

/// _db_register_query(sql) -> int — allocate/return a lock-free query handle.
pub fn db_register_query(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var sql_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "s", &sql_c) == 0) return null;
    return py.newInt(registerQuery(std.mem.span(sql_c)));
}

/// Evict stale column metadata for a specific SQL hash. Called during
/// cached-plan error recovery — after ALTER TABLE the column set has
/// changed, so the interned key array / column tuple / JSON key
/// fragments are all stale and would cause index-out-of-bounds panics
/// if reused with the new result shape.
///
/// Caller does NOT need to hold column_cache_mutex — this function
/// acquires it internally.
fn invalidateColumnCaches(sql_hash: u64) void {
    // Bump the registry generation so every lock-free RegKeys reader falls
    // back to the locked populate path and rebuilds against the new shape.
    _ = registry_gen.fetchAdd(1, .acq_rel);

    column_cache_mutex.lockDetaching();
    defer column_cache_mutex.unlock();

    // 1. Interned PyUnicode key array (db_query_dicts fast path). Retired:
    //    another thread may be building rows from it.
    if (interned_key_cache) |*ikc| {
        if (ikc.fetchRemove(sql_hash)) |removed| retireInternedKeys(removed.value);
    }

    // 2. Column name Python tuple (db_query tuples path)
    if (column_cache) |*cc| {
        if (cc.fetchRemove(sql_hash)) |removed| {
            c.Py_DecRef(removed.value);
        }
    }

    // 3. JSON key fragments (db_query_json path). Retired: another thread
    //    may be rendering rows from them.
    if (json_key_cache) |*jkc| {
        if (jkc.fetchRemove(sql_hash)) |removed| retireJsonKeys(removed.value);
    }
}

// Cached Python module references for type conversion (imported lazily, survive forever)
var py_datetime_mod: ?*c.PyObject = null;
var py_datetime_cls: ?*c.PyObject = null;
var py_date_cls: ?*c.PyObject = null;
var py_time_cls: ?*c.PyObject = null;
/// `datetime.timezone.utc` — the tzinfo every TIMESTAMPTZ decodes with. Held
/// beside the classes and published by the same flag, because the decode path
/// reads it on the same threads under the same rules.
var py_utc_tz: ?*c.PyObject = null;
var py_decimal_mod: ?*c.PyObject = null;
var py_decimal_cls: ?*c.PyObject = null;
var py_uuid_mod: ?*c.PyObject = null;
var py_uuid_cls: ?*c.PyObject = null;
/// `uuid.SafeUUID.unknown` — the enum member `uuid.UUID.__init__` defaults
/// `is_safe` to, and therefore the value every UUID the driver decodes carries.
/// Resolved and pinned once so filling the slot is a store of a constant.
var py_safe_uuid_unknown: ?*c.PyObject = null;
/// Byte offsets of `uuid.UUID`'s two object `__slots__` inside an instance,
/// read off the class's own member descriptors when the class is resolved.
var uuid_int_offset: usize = 0;
var uuid_is_safe_offset: usize = 0;
/// The two address classes an INET value decodes into, and the byte offsets of
/// the object `__slots__` each of them stores its state in.
var py_ipv4_address_cls: ?*c.PyObject = null;
var py_ipv6_address_cls: ?*c.PyObject = null;
var ipv4_ip_offset: usize = 0;
var ipv6_ip_offset: usize = 0;
var ipv6_scope_id_offset: usize = 0;
/// The two interface classes an INET value with a shorter-than-full prefix
/// decodes into (`10.1.2.3/24`). Each is a subclass of its address class that
/// adds no slots: the address lives in the inherited `_ip` (and `_scope_id`)
/// slot at the SAME offset — checked when the class is resolved — and the
/// prefix lives in the instance dict as `network`, `netmask` and `_prefixlen`,
/// which `newIpInterface` stores in the order `__init__` stores them.
var py_ipv4_interface_cls: ?*c.PyObject = null;
var py_ipv6_interface_cls: ?*c.PyObject = null;
var name_network: ?*c.PyObject = null;
/// The two network classes a CIDR value decodes into. A network keeps its
/// state in its instance dict, not in slots: `network_address`, `netmask`,
/// `_prefixlen`, and for the two longest prefixes a `hosts` override. The
/// decoder stores those four attributes, in the order `__init__` stores them,
/// through the interned names below.
var py_ipv4_network_cls: ?*c.PyObject = null;
var py_ipv6_network_cls: ?*c.PyObject = null;
var name_network_address: ?*c.PyObject = null;
var name_netmask: ?*c.PyObject = null;
var name_prefixlen: ?*c.PyObject = null;
var name_hosts: ?*c.PyObject = null;
var name_iter: ?*c.PyObject = null;
/// `functools.partial` and `builtins.iter`, which a /32 or /128 network's
/// `hosts` is built from (`singleHostIterator`).
var py_functools_partial: ?*c.PyObject = null;
var py_builtin_iter: ?*c.PyObject = null;
/// The netmask address of every prefix length, built and pinned once — the
/// same objects `_make_netmask` caches on the class, without its shared dict.
// bounded: an IPv4 prefix is 0..32, one slot each; newIpNetwork refuses a
// longer prefix before indexing.
var ipv4_netmasks: [IPV4_BITS + 1]?*c.PyObject = @splat(null);
// bounded: an IPv6 prefix is 0..128, one slot each; newIpNetwork refuses a
// longer prefix before indexing.
var ipv6_netmasks: [IPV6_BITS + 1]?*c.PyObject = @splat(null);
const IPV4_BITS: usize = 32;
const IPV6_BITS: usize = 128;

// The Python types the decoder builds values of are resolved ONCE, at module
// exec (`initPythonTypes`, called from main.zig's `module_exec`), on the
// importing thread, before any entry point of this module can be called. Every
// global below is written there and only read afterwards, so a decode reads
// them with plain loads and no flag, and nothing on a decode path imports or
// locks.
//
// They used to be resolved lazily on the first decode that needed them, under
// a native mutex held across the module import and attribute lookups.
// Running Python while holding a native mutex deadlocks against a
// stop-the-world pause on the free-threaded build: the holder, inside the
// import, parks at a safe point for the pause; a second attached thread
// decoding its first timestamp blocks on the mutex, never reaches a safe point,
// and the pause waits for it forever. `scripts/test_native_mutex_no_python.py`
// keeps any native lock in this driver from being held across a Python call.
//
// A class whose shape the direct construction below cannot honour (see
// `slotMemberOffset`) is left unpublished, and the decoder answers null for its
// values exactly as it would for a class it could not find. A stdlib module or
// attribute that cannot be imported at all fails the extension's import.
//
// Everything a group publishes is PINNED before it is stored. These objects
// live for the process by construction — a stdlib class or module-level
// function, resolved once and never replaced — and on the free-threaded build
// an ordinary shared object that a decode path calls per value is a reference
// count twenty-four worker threads take turns on: a thread that decrefs an
// object another thread owns queues that decref onto the owner's biased
// refcount queue behind the owner's mutex. An immortal object is never counted
// at all, so the read is free and stays free at width. Pinning is idempotent
// and is a no-op on the ones CPython already ships immortal (the static
// `_datetime` types), which is why it is spelled unconditionally rather than
// guarded by what a given build happens to make static.

/// Resolve every Python type the decoder and the bind path build or test
/// against. Called once from `module_exec`; -1 with the Python error set when a
/// stdlib module or attribute cannot be had, which fails the import.
pub fn initPythonTypes() c_int {
    const Step = struct { name: []const u8, run: *const fn () bool };
    // bounded: the resolver list, written out here.
    const steps = [_]Step{
        .{ .name = "datetime", .run = resolveDatetime },
        .{ .name = "decimal", .run = resolveDecimal },
        .{ .name = "uuid", .run = resolveUuid },
        .{ .name = "ipaddress", .run = resolveIpaddress },
        .{ .name = "PostgreSQL text", .run = resolvePgTextTypes },
    };
    for (steps) |step| {
        if (!step.run()) {
            if (c.PyErr_Occurred() == null) {
                py.setError("the database driver could not resolve the {s} types it decodes into", .{step.name});
            }
            return -1;
        }
    }
    return 0;
}

// ── Building a stdlib instance without entering its constructor ─────────────
//
// `uuid.UUID` and `ipaddress.IPv4Address`/`IPv6Address` are ordinary Python
// classes, so calling one runs interpreted code per decoded value: it re-parses
// the text this file just rendered from bytes it already had, and on the way it
// reads objects its own module shares with every other thread — the default
// argument tuple, `SafeUUID.unknown`, the module's mask constants. Measured on
// the free-threaded build, that construction runs at a tenth of what the same
// work does when nothing is shared, and it stays there when the class and its
// descriptors are pinned, because the residue is inside the constructor rather
// than around it.
//
// What each of those constructors ACTUALLY does is allocate the instance and
// store one or two integers into its `__slots__` — and a slot is a fixed byte
// offset inside the object that the class publishes, as a member descriptor, in
// its own dict. So the decoder does exactly that: allocate through the type's
// own allocator (which is what `object.__new__` calls) and store the values
// into the offsets, with no interpreted frame and nothing shared touched.
//
// The offsets are read once, when the class is resolved, from the descriptors
// themselves — never assumed. `slotMemberOffset` answers only for a class whose
// shape makes the direct store equivalent to what the constructor would have
// done: a fixed-size type that inherits `object.__new__`, exposing `name` as a
// non-relative, object-typed member whose slot lies inside the instance. If a
// future class does not answer that description the offset is not obtained, the
// resolver publishes nothing, and the decoder answers null exactly as it
// already does when the import or the attribute lookup fails — no second
// construction path, and a suite that decodes a UUID says so immediately.

/// The byte offset of `name` inside an instance of `cls`, when storing there
/// directly is the same thing the class's own constructor would do.
// attr-name: once: called only while the driver resolves its types at module exec.
fn slotMemberOffset(cls: *c.PyObject, name: [*c]const u8) ?usize {
    const tp: *c.PyTypeObject = @ptrCast(@alignCast(cls));
    // A variable-size type's instances do not have a fixed layout, and a type
    // with its own `__new__` may do something on construction this store would
    // skip. Neither describes the classes below.
    if (tp.*.tp_itemsize != 0) return null;
    if (tp.*.tp_alloc == null) return null;
    if (tp.*.tp_new != c.PyBaseObject_Type.tp_new) return null;

    const descr = c.PyObject_GetAttrString(cls, name) orelse {
        c.PyErr_Clear();
        return null;
    };
    defer c.Py_DecRef(descr);
    if (c.Py_TYPE(descr) != &c.PyMemberDescr_Type) return null;
    const member = @as(*c.PyMemberDescrObject, @ptrCast(@alignCast(descr))).*.d_member orelse return null;
    // `Py_T_OBJECT_EX` is the slot kind `__slots__` generates: one `PyObject *`
    // whose NULL reads as "unset". Anything else is a packed C field this store
    // would corrupt.
    if (member.*.type != c.Py_T_OBJECT_EX) return null;
    // A relative offset is counted from the end of the base type's layout and
    // needs the type's own resolution to become an address.
    if (member.*.flags & c.Py_RELATIVE_OFFSET != 0) return null;
    if (member.*.offset <= 0) return null;
    // checked: the line above refuses a zero or negative offset, so the cast is
    // of a positive Py_ssize_t, and the comparison two lines below is what
    // bounds it from above.
    const off: usize = @intCast(member.*.offset);
    if (off % @alignOf(?*c.PyObject) != 0) return null;
    if (tp.*.tp_basicsize <= 0) return null;
    // checked: the line above refuses a zero or negative instance size, so the
    // cast is of a positive Py_ssize_t.
    const basicsize: usize = @intCast(tp.*.tp_basicsize);
    // bounded: the slot is refused unless a whole pointer at `off` lies inside
    // the instance the type's own `tp_basicsize` says it allocates — the one
    // ceiling there is on where a member of this type may live. Written as a
    // subtraction from the size rather than an addition to the offset so no
    // sum can wrap before it is compared.
    if (off > basicsize or basicsize - off < @sizeOf(?*c.PyObject)) return null;
    return off;
}

/// Allocate an instance of `cls` with every slot NULL and no constructor run —
/// what `object.__new__(cls)` reduces to for a fixed-size type.
fn allocSlotted(cls: *c.PyObject) ?*c.PyObject {
    const tp: *c.PyTypeObject = @ptrCast(@alignCast(cls));
    const alloc = tp.*.tp_alloc orelse return null;
    return alloc(tp, 0);
}

/// Store `value` into the slot at `offset` of a freshly allocated `obj`,
/// stealing the reference. Only ever called on a slot the allocator just
/// zeroed, so there is no previous occupant to release.
inline fn storeSlot(obj: *c.PyObject, offset: usize, value: ?*c.PyObject) void {
    const base: [*]u8 = @ptrCast(obj);
    const slot: *?*c.PyObject = @ptrCast(@alignCast(base + offset));
    slot.* = value;
}

// attr-name: once: module-exec type resolution (initPythonTypes).
fn resolveDatetime() bool {
    // module-exec: run only by initPythonTypes from the module-exec slot, before any entry point.
    const m = c.PyImport_ImportModule("datetime") orelse return false;
    const dt = c.PyObject_GetAttrString(m, "datetime");
    const dcls = c.PyObject_GetAttrString(m, "date");
    const tcls = c.PyObject_GetAttrString(m, "time");
    // `timezone.utc` is the singleton, reached through the class rather than
    // through the module's `UTC` alias so the lookup does not depend on which
    // spellings a given interpreter exports.
    const tzcls = c.PyObject_GetAttrString(m, "timezone");
    const utc = if (tzcls) |t| c.PyObject_GetAttrString(t, "utc") else null;
    // The class was only the way to its singleton: INTERVAL and TIMETZ build
    // their timedelta and timezone through the datetime C API, not the class.
    if (tzcls) |t| c.Py_DecRef(t);
    if (dt == null or dcls == null or tcls == null or utc == null) {
        if (dt) |p| c.Py_DecRef(p);
        if (dcls) |p| c.Py_DecRef(p);
        if (tcls) |p| c.Py_DecRef(p);
        if (utc) |p| c.Py_DecRef(p);
        c.Py_DecRef(m);
        return false; // the lookup's AttributeError fails the import
    }
    lifetime.pin(dt.?);
    lifetime.pin(dcls.?);
    lifetime.pin(tcls.?);
    lifetime.pin(utc.?);
    py_datetime_mod = m;
    py_datetime_cls = dt;
    py_date_cls = dcls;
    py_time_cls = tcls;
    py_utc_tz = utc;
    return true;
}

/// The two address classes and their slot offsets, the two network classes,
/// the attribute names a network is filled through, and the netmask of every
/// prefix length.
///
/// Neither an address nor a network goes through a Python constructor: the
/// decoder knows the family from the wire, fills an address's `_ip` slot
/// itself, and stores a network's four attributes itself (`newIpNetwork`).
// attr-name: once: module-exec type resolution (initPythonTypes).
fn resolveIpaddress() bool {
    // module-exec: run only by initPythonTypes from the module-exec slot, before any entry point.
    const m = c.PyImport_ImportModule("ipaddress") orelse return false;
    defer c.Py_DecRef(m); // sys.modules keeps the module; the classes are what is kept here
    // One lookup site for all six classes, in the order the names below are
    // read back out of `all`.
    const names = [_][*:0]const u8{
        "IPv4Address", "IPv6Address",   "IPv4Network",
        "IPv6Network", "IPv4Interface", "IPv6Interface",
    };
    // bounded: one slot per entry of `names`, sized from it.
    var all: [names.len]?*c.PyObject = @splat(null);
    for (names, 0..) |name, i| {
        all[i] = c.PyObject_GetAttrString(m, name) orelse {
            for (all[0..i]) |q| c.Py_DecRef(q.?);
            return false; // the lookup's AttributeError fails the import
        };
    }
    const v4 = all[0];
    const v6 = all[1];
    const n4 = all[2];
    const n6 = all[3];
    const if4 = all[4];
    const if6 = all[5];
    const v4_ip = slotMemberOffset(v4.?, "_ip");
    const v6_ip = slotMemberOffset(v6.?, "_ip");
    const v6_scope = slotMemberOffset(v6.?, "_scope_id");
    // An interface is its address class plus an instance dict: its `_ip` (and
    // `_scope_id`) must be the very slot the address class declares, at the
    // same offset, or storing through the address offsets would write
    // somewhere else in the object.
    const if4_ip = slotMemberOffset(if4.?, "_ip");
    const if6_ip = slotMemberOffset(if6.?, "_ip");
    const if6_scope = slotMemberOffset(if6.?, "_scope_id");
    if (v4_ip == null or v6_ip == null or v6_scope == null or
        if4_ip != v4_ip or if6_ip != v6_ip or if6_scope != v6_scope or
        !constructsByAllocation(n4.?) or !constructsByAllocation(n6.?))
    {
        // A shape the direct construction cannot honour: left unpublished,
        // and INET/CIDR values decode to null (see the header above).
        for (all) |q| c.Py_DecRef(q.?);
        return true;
    }
    if (!internNetworkNames()) {
        for (all) |q| c.Py_DecRef(q.?);
        return false;
    }
    {
        const functools = c.PyImport_ImportModule("functools");
        const builtins = c.PyImport_ImportModule("builtins");
        const partial = if (functools) |f| c.PyObject_GetAttrString(f, "partial") else null;
        const iter_fn = if (builtins) |b| c.PyObject_GetAttrString(b, "iter") else null;
        if (functools) |f| c.Py_DecRef(f);
        if (builtins) |b| c.Py_DecRef(b);
        if (partial == null or iter_fn == null) {
            if (partial) |p| c.Py_DecRef(p);
            if (iter_fn) |p| c.Py_DecRef(p);
            for (all) |q| c.Py_DecRef(q.?);
            return false;
        }
        // Both live for the process: a stdlib type and a builtin.
        lifetime.pin(partial.?);
        lifetime.pin(iter_fn.?);
        py_functools_partial = partial;
        py_builtin_iter = iter_fn;
    }
    // Allocating an instance of a heap type takes a reference on the type, so
    // the six classes are pinned before any value is built from them.
    for (all) |q| lifetime.pin(q.?);
    ipv4_ip_offset = v4_ip.?;
    ipv6_ip_offset = v6_ip.?;
    ipv6_scope_id_offset = v6_scope.?;
    // The netmasks are built from the address classes, so the offsets above
    // are stored first. A failure fails the import; the classes are pinned
    // already, which is harmless — they live for the process anyway.
    if (!buildNetmasks(v4.?, v6.?)) return false;
    py_ipv4_address_cls = v4;
    py_ipv6_address_cls = v6;
    py_ipv4_network_cls = n4;
    py_ipv6_network_cls = n6;
    py_ipv4_interface_cls = if4;
    py_ipv6_interface_cls = if6;
    return true;
}

/// Does allocating an instance of `cls` through its own allocator give what
/// `object.__new__(cls)` gives — a fixed-size type that inherits object's
/// `__new__`? That is the precondition for building an instance without its
/// constructor and then doing what `__init__` does.
fn constructsByAllocation(cls: *c.PyObject) bool {
    const tp: *c.PyTypeObject = @ptrCast(@alignCast(cls));
    return tp.*.tp_itemsize == 0 and tp.*.tp_alloc != null and tp.*.tp_new == c.PyBaseObject_Type.tp_new;
}

/// Intern and pin the attribute names a network is filled through. Idempotent:
/// a name already interned by an earlier, failed attempt is kept.
fn internNetworkNames() bool {
    // bounded: a comptime list of the six attribute names, sized by its own
    // initializer; nothing is written into it at run time.
    const names = [_]struct { slot: *?*c.PyObject, text: [*:0]const u8 }{
        .{ .slot = &name_network_address, .text = "network_address" },
        .{ .slot = &name_netmask, .text = "netmask" },
        .{ .slot = &name_prefixlen, .text = "_prefixlen" },
        .{ .slot = &name_hosts, .text = "hosts" },
        .{ .slot = &name_iter, .text = "__iter__" },
        .{ .slot = &name_network, .text = "network" },
    };
    for (names) |n| {
        if (n.slot.* != null) continue;
        const s = c.PyUnicode_InternFromString(n.text) orelse return false;
        lifetime.pin(s);
        n.slot.* = s;
    }
    return true;
}

/// Build and pin the netmask address of every IPv4 and IPv6 prefix length.
/// Idempotent: a slot filled by an earlier, failed attempt is kept.
fn buildNetmasks(v4: *c.PyObject, v6: *c.PyObject) bool {
    for (&ipv4_netmasks, 0..) |*slot, prefix| {
        if (slot.* != null) continue;
        // bounded: an IPv4 address is four bytes.
        var bytes: [4]u8 = undefined;
        // checked: prefix is 0..32; 32 - prefix is 0..31 whenever the shift runs.
        const mask: u32 = if (prefix == 0) 0 else ~@as(u32, 0) << @intCast(IPV4_BITS - prefix);
        std.mem.writeInt(u32, &bytes, mask, .big);
        const addr = newIpAddress(v4, &bytes, ipv4_ip_offset, null) orelse return false;
        lifetime.pin(addr);
        slot.* = addr;
    }
    for (&ipv6_netmasks, 0..) |*slot, prefix| {
        if (slot.* != null) continue;
        // bounded: an IPv6 address is sixteen bytes.
        var bytes: [16]u8 = undefined;
        // checked: prefix is 0..128; 128 - prefix is 0..127 whenever the shift runs.
        const mask: u128 = if (prefix == 0) 0 else ~@as(u128, 0) << @intCast(IPV6_BITS - prefix);
        std.mem.writeInt(u128, &bytes, mask, .big);
        const addr = newIpAddress(v6, &bytes, ipv6_ip_offset, ipv6_scope_id_offset) orelse return false;
        lifetime.pin(addr);
        slot.* = addr;
    }
    return true;
}

// attr-name: once: module-exec type resolution (initPythonTypes).
fn resolveDecimal() bool {
    // module-exec: run only by initPythonTypes from the module-exec slot, before any entry point.
    const m = c.PyImport_ImportModule("decimal") orelse return false;
    const cls = c.PyObject_GetAttrString(m, "Decimal") orelse {
        c.Py_DecRef(m);
        return false;
    };
    lifetime.pin(cls);
    py_decimal_mod = m;
    py_decimal_cls = cls;
    return true;
}

/// `uuid.UUID`, the `SafeUUID.unknown` every decoded value carries, and the two
/// slot offsets the decoder stores through.
// attr-name: once: module-exec type resolution (initPythonTypes).
fn resolveUuid() bool {
    // module-exec: run only by initPythonTypes from the module-exec slot, before any entry point.
    const m = c.PyImport_ImportModule("uuid") orelse return false;
    const cls = c.PyObject_GetAttrString(m, "UUID");
    const safe_enum = c.PyObject_GetAttrString(m, "SafeUUID");
    const unknown = if (safe_enum) |e| c.PyObject_GetAttrString(e, "unknown") else null;
    if (safe_enum) |e| c.Py_DecRef(e);
    if (cls == null or unknown == null) {
        if (cls) |p| c.Py_DecRef(p);
        if (unknown) |p| c.Py_DecRef(p);
        c.Py_DecRef(m);
        return false; // the lookup's AttributeError fails the import
    }
    const int_off = slotMemberOffset(cls.?, "int");
    const safe_off = slotMemberOffset(cls.?, "is_safe");
    if (int_off == null or safe_off == null) {
        // A shape the direct construction cannot honour: left unpublished,
        // and UUID values decode to null (see the header above).
        c.Py_DecRef(cls.?);
        c.Py_DecRef(unknown.?);
        c.Py_DecRef(m);
        return true;
    }
    lifetime.pin(cls.?);
    // Pinned, so the store below hands the instance a reference that outlives
    // the process and the instance's own dealloc decref is a no-op on it.
    lifetime.pin(unknown.?);
    py_uuid_mod = m;
    py_uuid_cls = cls;
    py_safe_uuid_unknown = unknown;
    uuid_int_offset = int_off.?;
    uuid_is_safe_offset = safe_off.?;
    return true;
}

/// `enum.Enum`, and the tuple of the types whose `str()` IS the PostgreSQL text
/// form of the value.
///
/// The encode side needs to tell a type it can render from one it cannot, and
/// "it cannot" has to be an answer rather than a `str()` of whatever arrived —
/// so the renderable set is a LIST, not an assumption. It is exactly the set
/// the scalar bind path's final `PyObject_Str` branch renders correctly: a
/// Decimal, a date/time/datetime/timedelta, a UUID, an IP address or network.
/// Everything outside it is refused by name.
var py_enum_cls: ?*c.PyObject = null;
var py_pg_text_types: ?*c.PyObject = null;

// attr-name: once: module-exec type resolution (initPythonTypes).
fn resolvePgTextTypes() bool {
    // module-exec: run only by initPythonTypes from the module-exec slot, before any entry point.
    const dec_mod = c.PyImport_ImportModule("decimal") orelse return false;
    defer c.Py_DecRef(dec_mod);
    const dt_mod = c.PyImport_ImportModule("datetime") orelse return false;
    defer c.Py_DecRef(dt_mod);
    const uuid_mod = c.PyImport_ImportModule("uuid") orelse return false;
    defer c.Py_DecRef(uuid_mod);
    const ip_mod = c.PyImport_ImportModule("ipaddress") orelse return false;
    defer c.Py_DecRef(ip_mod);
    const enum_mod = c.PyImport_ImportModule("enum") orelse return false;
    defer c.Py_DecRef(enum_mod);

    const Spec = struct { mod: *c.PyObject, name: [*c]const u8 };
    // bounded: the class list itself, written out here — a comptime-sized array whose only
    // index is its own `for` below and whose length is what sizes the tuple it fills; no
    // length from outside the process reaches it.
    const specs = [_]Spec{
        .{ .mod = dec_mod, .name = "Decimal" },
        .{ .mod = dt_mod, .name = "datetime" },
        .{ .mod = dt_mod, .name = "date" },
        .{ .mod = dt_mod, .name = "time" },
        .{ .mod = dt_mod, .name = "timedelta" },
        .{ .mod = uuid_mod, .name = "UUID" },
        .{ .mod = ip_mod, .name = "IPv4Address" },
        .{ .mod = ip_mod, .name = "IPv6Address" },
        .{ .mod = ip_mod, .name = "IPv4Network" },
        .{ .mod = ip_mod, .name = "IPv6Network" },
        .{ .mod = ip_mod, .name = "IPv4Interface" },
        .{ .mod = ip_mod, .name = "IPv6Interface" },
    };

    const tuple = c.PyTuple_New(specs.len) orelse return false;
    for (specs, 0..) |spec, i| {
        const cls = c.PyObject_GetAttrString(spec.mod, spec.name) orelse {
            c.Py_DecRef(tuple);
            return false; // the lookup's AttributeError fails the import
        };
        // PyTuple_SetItem steals the reference it is given.
        _ = c.PyTuple_SetItem(tuple, @intCast(i), cls);
    }
    const enum_cls = c.PyObject_GetAttrString(enum_mod, "Enum") orelse {
        c.Py_DecRef(tuple);
        return false;
    };

    py_pg_text_types = tuple;
    py_enum_cls = enum_cls;
    return true;
}

/// True when `obj` is an `enum.Enum` member, whose VALUE is what a column holds.
fn isEnumMember(obj: *c.PyObject) bool {
    const cls = py_enum_cls orelse return false;
    const r = c.PyObject_IsInstance(obj, cls);
    if (r < 0) {
        c.PyErr_Clear();
        return false;
    }
    return r == 1;
}

/// True when `str(obj)` is the PostgreSQL text form of the value.
fn isPgTextType(obj: *c.PyObject) bool {
    const types = py_pg_text_types orelse return false;
    const r = c.PyObject_IsInstance(obj, types);
    if (r < 0) {
        c.PyErr_Clear();
        return false;
    }
    return r == 1;
}

// ── Decoding a column: the one contract ─────────────────────────────────────
//
// Every decoder below answers `?*c.PyObject`, and null means ONE thing: this
// value could not be decoded. A type the driver deliberately does not model,
// and a value outside what the Python type can hold, are answered as the VALUE
// None — never as null — so that null stays unambiguous all the way up.
//
// A null therefore ends the query. It used to be swallowed at the row loop as
// `orelse py.pyNone()`: a decoder that raised (a failed allocation in a slot
// fill, a JSON document past the parser's nesting limit, a class that raised)
// left its exception pending BEHIND a None, so the row said the column was
// NULL when the wire said it was not, and the next unrelated C-API call on that
// thread was the one that saw the exception — reported against a call that had
// nothing to do with it. A torn row that stays well formed is the worst shape a
// driver can produce, because nothing downstream can tell it from a real one.

/// How much of a column's name a decode failure quotes. PostgreSQL's own
/// identifier limit (NAMEDATALEN - 1, sixty-three bytes) is below it, so no
/// name a server can send is shortened by this; it is the ceiling on a value
/// that arrives from the wire, stated rather than assumed.
const MAX_NAMED_COLUMN_BYTES: usize = 128;

/// The inline per-row scratch every row loop starts with; a value that needs
/// more takes a heap buffer beside it, doubled from this until it fits.
const ROW_SCRATCH_BYTES: usize = 4096;

// The failures counter registers on the first failure rather than at startup:
// a driver that never fails a decode publishes no series, and one that does
// publishes it whether or not telemetry was configured — the count IS the
// evidence, and it is the only trace a decode failure leaves in a scrape.
// Registration is a `metrics.Once`: a thread that fails a decode while another
// is still registering waits for the counter instead of finding it null and
// dropping its own failure from the count.
var _dbd_decode_metrics: metrics.Once = .{};
var _dbd_decode_failures_counter: ?*metrics.DynCounter = null;

fn registerDbDecodeMetrics() void {
    @atomicStore(?*metrics.DynCounter, &_dbd_decode_failures_counter, metrics.registerCounter(
        "hyperdjango_native_decode_failures_total",
        "Result columns the native driver could not decode into a Python object.",
    ), .release);
}

/// Tally one result column the driver could not decode.
pub fn noteDecodeFailure() void {
    _dbd_decode_metrics.run(registerDbDecodeMetrics);
    if (@atomicLoad(?*metrics.DynCounter, &_dbd_decode_failures_counter, .acquire)) |cnt| cnt.inc(1);
}

// A pool that cannot read its database's catalogue for a column type it has
// not seen (pg.Pool.fetchTypes) renders that statement's columns through the
// fallback and asks again on the next one: nothing in any value says it
// happened. This counter is the trace, registered on the first failure under
// the same discipline as the decode-failures counter above.
var _dbd_catalog_metrics: metrics.Once = .{};
var _dbd_catalog_failures_counter: ?*metrics.DynCounter = null;

fn registerDbCatalogMetrics() void {
    @atomicStore(?*metrics.DynCounter, &_dbd_catalog_failures_counter, metrics.registerCounter(
        "hyperdjango_native_catalog_lookup_failures_total",
        "Catalogue lookups for a result column's type that failed; those columns were rendered by the fallback.",
    ), .release);
}

/// Tally one failed catalogue lookup; every pool this module creates calls it.
pub fn noteCatalogFailure() void {
    _dbd_catalog_metrics.run(registerDbCatalogMetrics);
    if (@atomicLoad(?*metrics.DynCounter, &_dbd_catalog_failures_counter, .acquire)) |cnt| cnt.inc(1);
}

/// Fail the query on behalf of one column that could not be decoded, and tally
/// it. Always answers null, so a row loop can `return raiseDecodeFailure(...)`.
///
/// The decoder's own exception says WHY (a MemoryError, a ValueError from a
/// JSON document too deeply nested); the exception raised here says WHERE — the
/// column's position, its name and its PostgreSQL type. Neither is worth losing,
/// so the decoder's becomes the cause of this one. The message reaches callers
/// as the driver's typed `DatabaseError`, the same as any other query failure.
noinline fn raiseDecodeFailure(col_names: []const []const u8, ci: usize, oid: i32) ?*c.PyObject {
    noteDecodeFailure();

    // bounded: MAX_NAMED_COLUMN_BYTES, above PostgreSQL's own identifier limit,
    // so the message carries the whole name of any column a server can send and
    // the slice is the ceiling rather than a truncation anyone reaches.
    const full = if (ci < col_names.len) col_names[ci] else "?";
    const name = full[0..@min(full.len, MAX_NAMED_COLUMN_BYTES)];
    // A pending exception is TAKEN here rather than left: PyErr_SetString would
    // otherwise drop it on the floor, which is the loss this whole path exists
    // to stop.
    const prior = c.PyErr_GetRaisedException();
    py.setError(
        "Failed to decode result column {d} ({s}) of PostgreSQL type OID {d}",
        .{ ci, name, oid },
    );
    keepAsContext(prior);
    return null;
}

/// Put an exception taken before a new one was raised back as the new one's
/// `__context__`, so the caller sees both WHERE (the new one) and WHY (the old).
fn keepAsContext(prior: ?*c.PyObject) void {
    const p = prior orelse return;
    if (c.PyErr_GetRaisedException()) |current| {
        // PyException_SetContext steals the reference to `p`.
        c.PyException_SetContext(current, p);
        c.PyErr_SetRaisedException(current);
    } else {
        // The new error could not be raised at all; the earlier exception is
        // the better of the two to keep.
        c.PyErr_SetRaisedException(p);
    }
}

/// Fail the query on behalf of one column whose METADATA could not be built:
/// its name as a Python string (a name the server sent in a client encoding
/// that is not UTF-8 is not one), the dict key interned from it, or the
/// `(name, oid)` pair `_db_get_last_columns` answers. The same contract as a
/// value that could not be decoded, one layer over it — a column whose name
/// read as None would be a torn result that stays well formed — so it is
/// tallied on the same counter and raised the same way, with whatever the
/// failed call raised kept as the context.
///
/// The name is NOT quoted: it is the thing that could not be turned into text.
/// The position and the type OID say which column it was.
noinline fn raiseColumnMetadataFailure(ci: usize, oid: i32) void {
    noteDecodeFailure();
    const prior = c.PyErr_GetRaisedException();
    py.setError(
        "Failed to decode the name of result column {d} of PostgreSQL type OID {d}",
        .{ ci, oid },
    );
    keepAsContext(prior);
}

/// The OID of result column `ci`, or 0 when the result carries none for it.
fn columnOid(oids: []const i32, ci: usize) i32 {
    return if (ci < oids.len) oids[ci] else 0;
}

/// One `(name, oid)` pair of a result's column metadata, or null with the
/// failed call's exception set.
fn columnMetadataPair(name: []const u8, oid: i32) ?*c.PyObject {
    const py_name = py.newString(name) orelse return null;
    defer c.Py_DecRef(py_name);
    const py_oid = py.newInt(oid) orelse return null;
    defer c.Py_DecRef(py_oid);
    return c.PyTuple_Pack(2, py_name, py_oid);
}

/// The `(name, oid)` TUPLE a result's columns are described by — what
/// `_db_get_last_columns` answers and cursor.description is built from. Null
/// means it could not be built, with the query's error set: a column whose
/// pair failed is raised through `raiseColumnMetadataFailure`, never stored
/// as None. A tuple because the column cache shares one per SQL text with
/// every thread and every Python reader; immutable by construction, where a
/// list was immutable only by the convention that nobody edited it.
fn buildColumnMetadata(result: *const pg.Result) ?*c.PyObject {
    const names = result.column_names;
    const py_cols = py.newTuple(names.len) orelse return null;
    for (names, 0..) |name, i| {
        const oid = columnOid(result._oids, i);
        const pair = columnMetadataPair(name, oid) orelse {
            // A tuple with unset slots is released safely; nothing else saw it.
            c.Py_DecRef(py_cols);
            raiseColumnMetadataFailure(i, oid);
            return null;
        };
        // checked: the index runs below the length the tuple was just created with.
        _ = c.PyTuple_SetItem(py_cols, @intCast(i), pair);
    }
    return py_cols;
}

/// Drop this thread's `last_columns` so cursor.description describes nothing
/// rather than a query it did not come from.
fn clearLastColumns() void {
    if (last_columns) |old| {
        if (!module_shutting_down.load(.acquire)) c.Py_DecRef(old);
    }
    last_columns = null;
}

/// Convert PostgreSQL timestamp (microseconds since 2000-01-01) to Python datetime.
///
/// `aware` decides whether the result carries `tzinfo=timezone.utc`, and it is
/// the column's type that decides `aware`: TIMESTAMPTZ names an instant and
/// gets the zone, TIMESTAMP names a wall clock and stays naive. The session
/// timezone is pinned to UTC at connect, so the microseconds on the wire are
/// already UTC and attaching the zone re-bases nothing — it states what the
/// value already meant.
///
/// Without it, the round trip through a TIMESTAMPTZ column was lossy in type:
/// the ORM writes an aware datetime and read back a naive one, so
/// `obj.created_at.tzinfo` was None after a refetch and comparing a refetched
/// timestamp with a freshly stamped one raised TypeError rather than
/// answering. Callers papered over that by normalising both sides.
fn pgTimestampToPyDatetime(usec: i64, aware: bool) ?*c.PyObject {
    const cls = py_datetime_cls orelse return null;

    // PostgreSQL stores timestamps as microseconds since 2000-01-01 00:00:00.
    // Decompose the calendar fields in Zig (same civil-from-days arithmetic as
    // the query_json render path) and construct datetime directly — no timezone
    // conversion (matches psycopg's behavior for TIMESTAMP). The previous
    // implementation went through time.gmtime + PySequence_GetItem, which leaked
    // six NEW PyObject refs per call (a real +MB/300k-row heap leak on the hot
    // timestamp path); computing in Zig avoids the Python round-trip entirely.
    const pg_epoch_offset: i64 = 946684800; // seconds from Unix to PG epoch
    // @divFloor (not @divTrunc) so total_sec pairs with @mod (which floors:
    // remaining_usec ∈ [0, 1e6)). For a negative usec with a nonzero fraction
    // @divTrunc rounds toward zero and leaves total_sec one second too high —
    // this MUST stay identical to pg_render.writeIsoTimestamp so the object and
    // query_json paths agree. See pg_render.zig for the worked example.
    const total_sec = @divFloor(usec, 1_000_000) + pg_epoch_offset;
    const remaining_usec = @mod(usec, 1_000_000);
    const days = @divFloor(total_sec, 86400);
    const sod = total_sec - days * 86400; // seconds of day [0, 86399]
    const civ = pg_render.civilFromDays(days);
    // datetime only spans years 1..9999 — outside that, fall back to None rather
    // than trap the unsigned cast / raise deep in Py_BuildValue.
    if (civ.y < 1 or civ.y > 9999) return null;

    // The tzinfo goes in as datetime's eighth positional argument. `O` borrows
    // the reference and Py_BuildValue incref's it into the tuple, so the cached
    // singleton is not consumed.
    const dt_args = if (aware) c.Py_BuildValue(
        "(lllllllO)",
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(civ.y)), // year
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(civ.m)), // month
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(civ.d)), // day
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(@divTrunc(sod, 3600))), // hour
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(@divTrunc(@mod(sod, 3600), 60))), // minute
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(@mod(sod, 60))), // second
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(remaining_usec)), // microsecond
        py_utc_tz orelse return null, // tzinfo
    ) orelse return null else c.Py_BuildValue(
        "(lllllll)",
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(civ.y)), // year
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(civ.m)), // month
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(civ.d)), // day
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(@divTrunc(sod, 3600))), // hour
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(@divTrunc(@mod(sod, 3600), 60))), // minute
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(@mod(sod, 60))), // second
        // checked: the civil-date fields come from civilFromDays, which produces a month in
        // [1,12] and a day in [1,31], and the year was refused outside 1..9999 before this
        // call; sod is seconds-of-day in [0, 86399] and the microsecond remainder is in [0,
        // 1000000).
        @as(c_long, @intCast(remaining_usec)), // microsecond
    ) orelse return null;
    defer c.Py_DecRef(dt_args);
    return c.PyObject_Call(cls, dt_args, null);
}

/// Convert PostgreSQL date (days since 2000-01-01) to Python date.
fn pgDateToPyDate(days: i32) ?*c.PyObject {
    const cls = py_date_cls orelse return null;
    // 2000-01-01 as Python ordinal = 730120
    const pg_epoch_ordinal: i64 = 730120;
    const ordinal = @as(i64, days) + pg_epoch_ordinal;
    // Python date.fromordinal accepts 1..3652059 (0001-01-01 .. 9999-12-31). A
    // BC date (PG stores them) or a far-future overflow lands outside that and
    // raises ValueError deep in the call — return None instead (consistent with
    // pgTimestampToPyDatetime and the query_json path, which already emits null).
    if (ordinal < 1 or ordinal > 3652059) return py.pyNone();
    const py_ord = py.newInt(ordinal);
    defer c.Py_DecRef(py_ord);

    // By the interned name (`names.zig`): once per DATE value decoded, a name
    // built from a C string per call missed the type attribute cache.
    return c.PyObject_CallMethodOneArg(cls, pynames.get(.fromordinal), py_ord);
}

/// Convert PostgreSQL time (microseconds since midnight) to Python time.
fn pgTimeToPyTime(usec: i64) ?*c.PyObject {
    const cls = py_time_cls orelse return null;
    const total_sec = @divTrunc(usec, 1_000_000);
    const remaining_usec = @mod(usec, 1_000_000);
    const hour = @divTrunc(total_sec, 3600);
    const minute = @divTrunc(@mod(total_sec, 3600), 60);
    const second = @mod(total_sec, 60);

    // PostgreSQL's TIME domain includes '24:00:00', which Python's time (hour
    // 0..23) rejects — calling time(24,...) raises ValueError and poisons the
    // interpreter error state. Return the ISO string instead (identical to what
    // the query_json path emits: writeIsoTime happily renders "24:00:00").
    if (hour >= 24 or hour < 0) {
        // bounded: the exact width of the fixed-width textual form written into it, and the
        // renderer refuses rather than writing a partial one.
        var tbuf: [20]u8 = undefined;
        const s = pg_render.writeIsoTime(&tbuf, usec) orelse return null;
        return py.newString(s);
    }

    const args = c.Py_BuildValue("llll", hour, minute, second, remaining_usec) orelse return null;
    defer c.Py_DecRef(args);
    return c.PyObject_Call(cls, args, null);
}

/// Convert PostgreSQL NUMERIC binary to Python Decimal.
fn pgNumericToPyDecimal(data: []const u8) ?*c.PyObject {
    const cls = py_decimal_cls orelse return null;
    // 64 base-10000 groups = 256 decimal digits + sign + '.' = 258 worst case;
    // 288 adds scientific-exponent slack. A 256-digit value truncated its last
    // digit at 256.
    // bounded: 64 base-10000 groups is 256 decimal digits plus a sign and a point, and
    // pgNumericToStr refuses to write past the slice it is given.
    var buf: [288]u8 = undefined;
    const str_val = pg_render.pgNumericToStr(data, &buf) orelse return null;
    const py_str = py.newString(str_val) orelse return null;
    defer c.Py_DecRef(py_str);
    const args = c.PyTuple_Pack(1, py_str) orelse return null;
    defer c.Py_DecRef(args);
    return c.PyObject_Call(cls, args, null);
}

/// The wire width of a PostgreSQL UUID, and the number of bytes the decoder
/// reads out of a value claiming to be one.
const UUID_BYTES = 16;

/// Convert PostgreSQL UUID (16 bytes) to Python uuid.UUID.
///
/// Built by allocating the instance and filling its two slots rather than by
/// calling the class: `UUID.__init__` would re-parse the thirty-two hex digits
/// this function would first have rendered FROM the very bytes it already
/// holds, and would read its own module's shared objects while doing it.
fn pgUuidToPyUuid(data: []const u8) ?*c.PyObject {
    // bounded: sixteen bytes is the width of a UUID on the wire; a value
    // shorter than that is refused here rather than read past.
    if (data.len < UUID_BYTES) return null;
    const cls = py_uuid_cls orelse return null;
    const obj = allocSlotted(cls) orelse return null;
    const value = c.PyLong_FromUnsignedNativeBytes(
        data.ptr,
        UUID_BYTES,
        c.Py_ASNATIVEBYTES_BIG_ENDIAN,
    ) orelse {
        c.Py_DecRef(obj);
        return null;
    };
    storeSlot(obj, uuid_int_offset, value);
    storeSlot(obj, uuid_is_safe_offset, py_safe_uuid_unknown);
    return obj;
}

// ── Binary array decoding (multi-dimensional aware) ─────────────────────────
// Binary array layout: int32 ndim, int32 flags, int32 elem_oid, then per dim
// [int32 length, int32 lower_bound], then elements in row-major order, each
// [int32 len (-1 = null) + len bytes]. The previous per-type converters read
// nelems from data[12..16] (dim-0 length) and flattened everything after the
// first dimension header — silently truncating a 2-D array to its first row.
// These helpers honor ndim and reconstruct nested Python lists.

const MAX_ARRAY_DIMS = 6; // PostgreSQL's MAXDIM

const ArrayHeader = struct {
    ndim: i32,
    // bounded: MAX_ARRAY_DIMS dimensions, and readArrayHeader refuses a header declaring more
    // before filling any of them.
    dims: [MAX_ARRAY_DIMS]i32,
    data_off: usize, // byte offset where element payload begins
};

/// Read a binary array's header, or null for one that is not an array.
///
/// PostgreSQL sends an empty array as ndim 0 and never a dimension of length
/// 0, so a dimension below 1 is refused; and every element costs at least its
/// four length bytes, so dimensions whose product is more elements than the
/// payload can hold are refused before a single one is decoded. Without that
/// bound a header of a few dozen bytes could promise billions of elements —
/// or, with a zero-length inner dimension, billions of empty nested lists that
/// no element check would ever stop.
fn readArrayHeader(data: []const u8) ?ArrayHeader {
    if (data.len < 12) return null;
    const ndim = std.mem.readInt(i32, data[0..4], .big);
    if (ndim < 0 or ndim > MAX_ARRAY_DIMS) return null;
    var hdr = ArrayHeader{ .ndim = ndim, .dims = undefined, .data_off = 12 };
    var off: usize = 12; // skip ndim + flags + elem_oid
    var elements: u64 = 1;
    var d: usize = 0;
    // checked: readArrayHeader refuses a negative ndim, and one past MAX_ARRAY_DIMS, two lines
    // above.
    while (d < @as(usize, @intCast(ndim))) : (d += 1) {
        if (off + 8 > data.len) return null;
        const len = std.mem.readInt(i32, data[off..][0..4], .big);
        if (len < 1) return null;
        hdr.dims[d] = len;
        // checked: len is at least 1, and the product is refused as soon as it passes the
        // payload length, so it never overflows a u64.
        elements *= @as(u64, @intCast(len));
        if (elements > data.len) return null;
        off += 8; // dim length + lower bound
    }
    if (ndim > 0 and elements * 4 > data.len - off) return null;
    hdr.data_off = off;
    return hdr;
}

/// Decode a single leaf array element (already sliced to its payload bytes) into
/// a native Python object, dispatching on the ARRAY type OID. Null is the
/// element's decode failure, and the array it belongs to fails with it — an
/// element narrower than the type it claims is a malformed value, not a null
/// one, and the two must not read the same in the list a caller gets.
fn decodeArrayElem(elem: []const u8, array_oid: i32) ?*c.PyObject {
    return switch (array_oid) {
        1005 => if (elem.len >= 2) py.newInt(@as(i64, std.mem.readInt(i16, elem[0..2], .big))) else null, // int2[]
        1007 => if (elem.len >= 4) py.newInt(@as(i64, std.mem.readInt(i32, elem[0..4], .big))) else null, // int4[]
        // oid[]: an oid is unsigned, so 4294967295 is that number, never -1.
        1028 => if (pg_render.unsignedValue(26, elem)) |v| py.newInt(@intCast(v)) else null,
        1016 => if (elem.len >= 8) py.newInt(std.mem.readInt(i64, elem[0..8], .big)) else null, // int8[]
        1000 => if (elem.len >= 1) (if (elem[0] != 0) py.pyTrue() else py.pyFalse()) else null, // bool[]
        1021 => if (elem.len >= 4) c.PyFloat_FromDouble(pg_render.float4AsDouble(@bitCast(std.mem.readInt(u32, elem[0..4], .big)))) else null, // float4[], as a float4 scalar
        1022 => if (elem.len >= 8) c.PyFloat_FromDouble(@bitCast(std.mem.readInt(u64, elem[0..8], .big))) else null, // float8[]
        1003, 1009, 1015 => py.newString(elem), // name[]/text[]/varchar[]
        1115 => if (elem.len >= 8) pgTimestampToPyDatetime(std.mem.readInt(i64, elem[0..8], .big), false) else null, // timestamp[]
        1185 => if (elem.len >= 8) pgTimestampToPyDatetime(std.mem.readInt(i64, elem[0..8], .big), true) else null, // timestamptz[]
        1182 => if (elem.len >= 4) pgDateToPyDate(std.mem.readInt(i32, elem[0..4], .big)) else null, // date[]
        1183 => if (elem.len >= 8) pgTimeToPyTime(std.mem.readInt(i64, elem[0..8], .big)) else null, // time[]
        1270 => if (elem.len >= 12) pgTimetzToPython(std.mem.readInt(i64, elem[0..8], .big), std.mem.readInt(i32, elem[8..12], .big)) else null, // timetz[], as a timetz scalar
        1231 => pgNumericToPyDecimal(elem), // numeric[]
        2951 => pgUuidToPyUuid(elem), // uuid[]
        1001 => py.newBytes(elem), // bytea[]
        3807 => if (pg_render.jsonbText(elem)) |j| json_parser.jsonToPython(j) else null, // jsonb[]
        199 => json_parser.jsonToPython(elem), // json[]
        1041, 651 => pgInetToPython(elem), // inet[] / cidr[]
        1187 => pgIntervalToPyTimedelta(elem), // interval[]
        // An enum array's OID is assigned by the database, so it cannot appear
        // in this table; its elements are labels, which is what this arm gives.
        else => py.newString(elem),
    };
}

/// Recursively build the Python list for dimension `dim_idx`, advancing
/// `offset` through the row-major element stream.
fn buildArrayDim(data: []const u8, offset: *usize, dims: []const i32, dim_idx: usize, array_oid: i32) ?*c.PyObject {
    const count = dims[dim_idx];
    const list = c.PyList_New(0) orelse return null;
    const is_leaf = dim_idx + 1 >= dims.len;
    var i: i32 = 0;
    while (i < count) : (i += 1) {
        var child: ?*c.PyObject = undefined;
        if (is_leaf) {
            // A payload that ends in the middle of the elements the dimensions
            // promised is a malformed value, not a shorter one: stopping here
            // and answering the elements read so far hands the caller a list
            // that is well formed and wrong.
            if (offset.* + 4 > data.len) {
                c.Py_DecRef(list);
                return null;
            }
            const elem_len = std.mem.readInt(i32, data[offset.*..][0..4], .big);
            offset.* += 4;
            if (elem_len < 0) {
                // A negative element length IS the array's spelling of NULL.
                child = py.pyNone();
            } else {
                // checked: the branch above handles a negative element length as a NULL, and
                // the next line refuses unless the payload is fully present.
                const elen: usize = @intCast(elem_len);
                if (offset.* + elen > data.len) {
                    c.Py_DecRef(list);
                    return null;
                }
                child = decodeArrayElem(data[offset.*..][0..elen], array_oid);
                offset.* += elen;
            }
        } else {
            child = buildArrayDim(data, offset, dims, dim_idx + 1, array_oid);
        }
        // An element that failed to decode fails the whole array: appending
        // None for it would put a value in the list that reads exactly like an
        // element the server sent as NULL, and would leave whatever the element
        // decoder raised pending behind it.
        const v = child orelse {
            c.Py_DecRef(list);
            return null;
        };
        if (c.PyList_Append(list, v) != 0) {
            c.Py_DecRef(v);
            c.Py_DecRef(list);
            return null;
        }
        c.Py_DecRef(v);
    }
    return list;
}

/// Convert any PostgreSQL binary array to a (possibly nested) Python list,
/// honoring the true dimensionality. `array_oid` is the array type OID.
fn pgArrayToPyList(data: []const u8, array_oid: i32) ?*c.PyObject {
    // An empty array still carries a full header, with ndim zero — a payload
    // this cannot read a header out of at all is malformed, and answering the
    // empty list for it says the column held an empty array when it did not.
    const hdr = readArrayHeader(data) orelse return null;
    if (hdr.ndim == 0) return c.PyList_New(0);
    var offset = hdr.data_off;
    // checked: readArrayHeader refuses a negative ndim and one past MAX_ARRAY_DIMS, which is
    // the size of the dims array.
    return buildArrayDim(data, &offset, hdr.dims[0..@intCast(hdr.ndim)], 0, array_oid);
}

/// Convert PostgreSQL INTERVAL (16 bytes) to Python timedelta.
/// Binary format: 8 bytes microseconds + 4 bytes days + 4 bytes months
///
/// Built through the datetime C API's `Delta_FromDelta` — the constructor
/// `timedelta(days=, seconds=, microseconds=)` itself ends in — rather than by
/// calling the class with a keyword dict. The keyword form cost three
/// `PyDict_SetItemString` calls per value, each of which makes a str from a C
/// string and interns it through the interpreter's interned table, and then a
/// keyword-parsing call; none of that is needed to say three integers.
///
/// The result is the same object the keyword call made, including when it
/// refuses: the C API takes C ints, so the value is normalized here first —
/// seconds carried into days, as `timedelta` does — and a day count that does
/// not fit a C int raises exactly what `timedelta` raises for it
/// (`PyLong_AsInt`'s OverflowError), while one that fits but passes
/// `timedelta.max` is refused by `Delta_FromDelta` with timedelta's own
/// "must have magnitude" OverflowError.
fn pgIntervalToPyTimedelta(data: []const u8) ?*c.PyObject {
    const parts = pg_render.pgIntervalParts(data) orelse return null;
    // The day count folds months at thirty days (at most about 6.7e10) and the
    // seconds are the floored microseconds (at most about 9.2e12): their sum in
    // seconds is far inside an i128, so the carry below cannot overflow.
    const total_secs: i128 = @as(i128, parts.days) * 86_400 + @as(i128, parts.seconds);
    const days = @divFloor(total_secs, 86_400);
    if (days < std.math.minInt(c_int) or days > std.math.maxInt(c_int)) {
        c.PyErr_SetString(c.PyExc_OverflowError, "Python int too large to convert to C int");
        return null;
    }
    const api = c.PyDateTimeAPI.?;
    return api.*.Delta_FromDelta.?(
        // checked: the line above refuses a day count outside the c_int range.
        @intCast(days),
        // checked: @mod with a positive divisor is in [0, 86399].
        @intCast(@mod(total_secs, 86_400)),
        // checked: pgIntervalParts takes the microseconds @mod 1e6, so this is in [0, 999999].
        @intCast(parts.usec),
        1,
        api.*.DeltaType,
    );
}

/// PostgreSQL's own address-family codes inside an INET or CIDR value. They are
/// the wire form, deliberately not the host's `AF_INET`/`AF_INET6`, so a value
/// written on one platform reads the same on another.
const PG_AF_INET = 2;
const PG_AF_INET6 = 3;

/// Build an `IPv4Address` or `IPv6Address` from the address bytes themselves.
///
/// Both classes hold an address as one integer in a `__slots__` member, and
/// both accept exactly that integer through their constructor — so this is the
/// same object, arrived at without rendering the bytes to text for the class to
/// parse back into the number they already were.
fn newIpAddress(cls: *c.PyObject, addr: []const u8, ip_offset: usize, scope_offset: ?usize) ?*c.PyObject {
    const obj = allocSlotted(cls) orelse return null;
    const value = c.PyLong_FromUnsignedNativeBytes(
        addr.ptr,
        addr.len,
        c.Py_ASNATIVEBYTES_BIG_ENDIAN,
    ) orelse {
        c.Py_DecRef(obj);
        return null;
    };
    storeSlot(obj, ip_offset, value);
    // An IPv6 address carries a second slot, the zone identifier, which no
    // PostgreSQL value has. Its absence is spelled None rather than left unset:
    // an unset slot raises AttributeError on every read of it.
    if (scope_offset) |off| storeSlot(obj, off, py.noneBorrowed());
    return obj;
}

/// Convert PostgreSQL INET/CIDR binary to Python ipaddress object.
/// Binary: family(1) + mask_bits(1) + is_cidr(1) + addr_len(1) + addr(4|16)
fn pgInetToPython(data: []const u8) ?*c.PyObject {
    if (data.len < 4) return null;
    const family = data[0];
    const is_cidr = data[2];
    const addr_len = data[3];
    // bounded: the header's fourth byte says how many address bytes follow, and
    // a value that does not carry them is refused rather than read past.
    if (data.len < 4 + @as(usize, addr_len)) return null;

    // The ipaddress classes and callables were resolved once, at module exec
    // (`initPythonTypes`). Importing the module and reading the attribute here
    // — per decoded value, on every row — was a sys.modules lookup and two
    // shared reference counts per address.
    const mask_bits = data[1];
    if (is_cidr == 0) {
        // An INET value is an address AND a prefix length. At the family's
        // full width (/32, /128 — what `'10.0.0.1'::inet` holds) the prefix
        // says nothing beyond the address, and the value is the address class
        // itself. Any shorter prefix is part of the value: it decodes to the
        // interface class, which carries it, so binding the value back writes
        // `10.1.2.3/24` and not `10.1.2.3/32`.
        if (family == PG_AF_INET and addr_len == 4) {
            if (mask_bits == IPV4_BITS) {
                const cls = py_ipv4_address_cls orelse return null;
                return newIpAddress(cls, data[4..8], ipv4_ip_offset, null);
            }
            return newIpInterface(false, data[4..8], mask_bits);
        }
        if (family == PG_AF_INET6 and addr_len == 16) {
            if (mask_bits == IPV6_BITS) {
                const cls = py_ipv6_address_cls orelse return null;
                return newIpAddress(cls, data[4..20], ipv6_ip_offset, ipv6_scope_id_offset);
            }
            return newIpInterface(true, data[4..20], mask_bits);
        }
        // Neither address family, or an address the family's width does not
        // account for: a malformed INET value, not an absent one.
        return null;
    }

    if (family == PG_AF_INET and addr_len == 4) return newIpNetwork(false, data[4..8], mask_bits);
    if (family == PG_AF_INET6 and addr_len == 16) return newIpNetwork(true, data[4..20], mask_bits);
    return null;
}

// The INET/CIDR payload checks live beside the JSON renderer
// (`pg.types.render`), so the object path here and both JSON writers refuse
// exactly the same payloads.
const prefixMaskByte = pg_render.prefixMaskByte;
const CidrDefect = pg_render.CidrDefect;
const cidrDefect = pg_render.cidrDefect;

/// Raise the ValueError that names why an INET/CIDR payload is not a value
/// PostgreSQL could have sent. The object path's decoders and the
/// `_db_query_json` renderer raise this one message for the same payload.
fn raiseInetDefect(d: pg_render.InetDefect) void {
    const kind: []const u8 = if (d.is_cidr) "CIDR" else "INET";
    switch (d.defect) {
        .prefix_too_long => py.setValueError(
            "malformed {s} value: prefix length {d} is longer than the address's {d} bits",
            .{ kind, d.prefix, d.max_bits },
        ),
        .host_bits_set => py.setValueError(
            "malformed {s} value: host bits set past the /{d} prefix",
            .{ kind, d.prefix },
        ),
    }
}

/// The reason for a `_db_query_json` refusal of an INET/CIDR column, set as
/// the pending exception the decode failure keeps as its context — the same
/// ValueError the object path raises for those bytes. A payload refused for
/// another reason (a length or a family the driver does not decode) has none
/// to give, as on the object path.
fn setInetPayloadError(data: []const u8) void {
    if (pg_render.inetPayloadDefect(data)) |d| raiseInetDefect(d);
}

/// Build an `IPv4Network` or `IPv6Network` from a CIDR value's address bytes
/// and prefix length — the object `ip_network(text)` builds, without the text.
///
/// `ip_network` rendered-and-reparsed the value, called the class through a
/// keyword dict, and inside `__init__` reached the class's shared
/// `_netmask_cache` through `_make_netmask`, a classmethod looked up by name.
/// What `__init__` leaves on the instance is four attributes in its dict —
/// `network_address`, `netmask`, `_prefixlen`, and for the two longest
/// prefixes a `hosts` override — and every method, `__eq__`, `__hash__`,
/// `__str__`, `__reduce__` and the cached properties read only those. So the
/// decoder allocates the instance (what `object.__new__` does) and stores the
/// same four, in the same order, from the wire:
///
/// * `network_address` — a fresh address built from the bytes, as `__init__`
///   builds one;
/// * `netmask` — the pinned address for the prefix length, equal to the one
///   `_make_netmask` caches;
/// * `_prefixlen` — the prefix length as an int;
/// * `hosts`, for the two longest prefixes only — for /31 (/127) the
///   instance's own bound `__iter__`, exactly what `__init__` stores; for /32
///   (/128) a closure-free callable answering a tuple iterator over the one
///   address, which is what `__init__`'s lambda answers
///   (`singleHostIterator`).
///
/// A CIDR value's host bits are zero by construction: PostgreSQL refuses a
/// cidr with host bits set on input and on binary receive. A payload that has
/// them, or a prefix longer than the family allows, is malformed wire data
/// and is refused with a ValueError naming why — the same refusal
/// `ip_network(text, strict=True)` makes — rather than silently masked, which
/// would decode to a different network than the bytes said.
fn newIpNetwork(v6: bool, addr: []const u8, prefix_byte: u8) ?*c.PyObject {
    const max_bits: usize = if (v6) IPV6_BITS else IPV4_BITS;
    const prefix: usize = prefix_byte;
    if (cidrDefect(addr, prefix, max_bits)) |defect| {
        raiseInetDefect(.{ .defect = defect, .is_cidr = true, .prefix = prefix_byte, .max_bits = max_bits });
        return null;
    }
    return buildIpNetwork(v6, addr, prefix);
}

/// Allocate and fill the network for `addr` and `prefix`, which the caller has
/// already checked: the prefix is at most the family's width and no host bit
/// past it is set.
fn buildIpNetwork(v6: bool, addr: []const u8, prefix: usize) ?*c.PyObject {
    const max_bits: usize = if (v6) IPV6_BITS else IPV4_BITS;
    // The callers refuse a longer prefix with a named error first; this keeps
    // the netmask index below provably inside its table on its own.
    if (prefix > max_bits) return null;
    const cls = (if (v6) py_ipv6_network_cls else py_ipv4_network_cls) orelse return null;
    const network_address = (if (v6)
        newIpAddress(py_ipv6_address_cls orelse return null, addr, ipv6_ip_offset, ipv6_scope_id_offset)
    else
        newIpAddress(py_ipv4_address_cls orelse return null, addr, ipv4_ip_offset, null)) orelse return null;
    defer c.Py_DecRef(network_address);
    // checked: prefix was refused above unless it is at most max_bits, and each table has
    // max_bits + 1 slots.
    const netmask = (if (v6) ipv6_netmasks[prefix] else ipv4_netmasks[prefix]) orelse return null;
    // checked: prefix is at most 128. A small int, which CPython keeps immortal.
    const prefixlen = c.PyLong_FromLong(@intCast(prefix)) orelse return null;
    defer c.Py_DecRef(prefixlen);

    const obj = allocSlotted(cls) orelse return null;
    if (c.PyObject_SetAttr(obj, name_network_address, network_address) != 0 or
        c.PyObject_SetAttr(obj, name_netmask, netmask) != 0 or
        c.PyObject_SetAttr(obj, name_prefixlen, prefixlen) != 0)
    {
        c.Py_DecRef(obj);
        return null;
    }
    const hosts: ?*c.PyObject = if (prefix + 1 == max_bits)
        // `self.hosts = self.__iter__`, as `__init__` stores it.
        c.PyObject_GetAttr(obj, name_iter)
    else if (prefix == max_bits)
        singleHostIterator(network_address)
    else
        return obj;
    const h = hosts orelse {
        c.Py_DecRef(obj);
        return null;
    };
    defer c.Py_DecRef(h);
    if (c.PyObject_SetAttr(obj, name_hosts, h) != 0) {
        c.Py_DecRef(obj);
        return null;
    }
    return obj;
}

/// Build an `IPv4Interface` or `IPv6Interface` from an INET value whose prefix
/// is shorter than the family's width — the object `ip_interface(text)`
/// builds, without the text.
///
/// Built natively, as the address and the network are, and sound on 3.14 for
/// the same reason: an interface class is its address class with no
/// `__slots__` of its own and no `__new__`, so an instance is the address's
/// slot layout plus an instance dict. `__init__` does three things after
/// `IPv4Address.__init__` stores the integer in `_ip` (and, for IPv6, None in
/// `_scope_id`): it stores `network` — the `strict=False` network of the
/// address and prefix —, then `netmask` (that network's own netmask) and
/// `_prefixlen`. Every method of the class (`__str__`, `__eq__`, `__hash__`,
/// `__lt__`, `with_prefixlen`, the cached `hostmask`, `__reduce__`) reads only
/// those. The resolver checked that the interface's `_ip`/`_scope_id` ARE the
/// address class's slots at the same offsets, so the decoder allocates the
/// instance, stores the address slots exactly as `newIpAddress` does, and sets
/// the three attributes in the same order through interned names — the network
/// built by `buildIpNetwork` from the address masked to the prefix, which is
/// what `strict=False` does. No interpreted frame, no text rendered and
/// re-parsed, no keyword dict.
///
/// A prefix longer than the family's width is malformed wire data and is
/// refused with a ValueError naming it; the full width never reaches here (it
/// is the address class).
fn newIpInterface(v6: bool, addr: []const u8, prefix_byte: u8) ?*c.PyObject {
    const max_bits: usize = if (v6) IPV6_BITS else IPV4_BITS;
    const prefix: usize = prefix_byte;
    if (prefix > max_bits) {
        raiseInetDefect(.{ .defect = .prefix_too_long, .is_cidr = false, .prefix = prefix_byte, .max_bits = max_bits });
        return null;
    }
    // bounded: an address is at most sixteen bytes (IPv6); the caller passes
    // exactly four or sixteen, and a wider one is refused before the copy.
    var masked_buf: [16]u8 = undefined;
    if (addr.len > masked_buf.len) return null;
    const masked = masked_buf[0..addr.len];
    for (addr, 0..) |b, i| masked[i] = b & prefixMaskByte(prefix, i);

    const cls = (if (v6) py_ipv6_interface_cls else py_ipv4_interface_cls) orelse return null;
    const network = buildIpNetwork(v6, masked, prefix) orelse return null;
    defer c.Py_DecRef(network);
    // checked: prefix was refused above unless it is at most max_bits, and each table has
    // max_bits + 1 slots.
    const netmask = (if (v6) ipv6_netmasks[prefix] else ipv4_netmasks[prefix]) orelse return null;
    // checked: prefix is at most 128. A small int, which CPython keeps immortal.
    const prefixlen = c.PyLong_FromLong(@intCast(prefix)) orelse return null;
    defer c.Py_DecRef(prefixlen);

    const value = c.PyLong_FromUnsignedNativeBytes(
        addr.ptr,
        addr.len,
        c.Py_ASNATIVEBYTES_BIG_ENDIAN,
    ) orelse return null;
    const obj = allocSlotted(cls) orelse {
        c.Py_DecRef(value);
        return null;
    };
    // The address slots, exactly as `newIpAddress` fills them.
    if (v6) {
        storeSlot(obj, ipv6_ip_offset, value);
        storeSlot(obj, ipv6_scope_id_offset, py.noneBorrowed());
    } else {
        storeSlot(obj, ipv4_ip_offset, value);
    }
    if (c.PyObject_SetAttr(obj, name_network, network) != 0 or
        c.PyObject_SetAttr(obj, name_netmask, netmask) != 0 or
        c.PyObject_SetAttr(obj, name_prefixlen, prefixlen) != 0)
    {
        c.Py_DecRef(obj);
        return null;
    }
    return obj;
}

/// `functools.partial(iter, (address,))` — the longest prefix's `hosts`.
///
/// `__init__` stores `lambda: iter((IPv4Address(addr),))` there: a callable
/// that answers a tuple iterator over the one address and holds no reference
/// to the network. A partial of `iter` over a one-tuple is that same callable
/// — the same iterator type over an equal address — built without a closure.
/// Storing the network's own bound `__iter__` instead would give the same
/// list, but would tie the network into a reference cycle `__init__` does not
/// make, leaving every /32 or /128 decoded to wait for the cycle collector.
fn singleHostIterator(address: *c.PyObject) ?*c.PyObject {
    const partial = py_functools_partial orelse return null;
    const iter_fn = py_builtin_iter orelse return null;
    const one = c.PyTuple_Pack(1, address) orelse return null;
    defer c.Py_DecRef(one);
    const args = [_]?*c.PyObject{ iter_fn, one };
    return py.PyObject_Vectorcall(partial, &args, args.len, null);
}

/// Convert PostgreSQL TIMETZ (time with timezone) to Python time object.
/// Binary: 8 bytes microseconds + 4 bytes tz offset (seconds west of UTC, negated)
/// The fields of a TIMETZ value that fits Python's `time`, or null for one
/// that does not.
const TimetzFields = struct { hour: c_int, minute: c_int, second: c_int, micro: c_int, east_secs: i64 };

/// Split a TIMETZ's wire microseconds into the `time` fields — or null when
/// the hour is outside 0..23, which includes PostgreSQL's own `24:00:00` and
/// every value no server sends. Both fields are wire data, so every narrowing
/// happens after the range is known: the hour of an arbitrary i64 of
/// microseconds does not fit a c_int, and casting it first was a panic in a
/// safe build and a garbage hour in ReleaseFast.
fn timetzFields(usec: i64, tz_offset: i32) ?TimetzFields {
    const total_secs = @divTrunc(usec, 1_000_000);
    const hour = @divTrunc(total_secs, 3600);
    if (hour < 0 or hour >= 24) return null;
    return .{
        // checked: the line above refuses an hour outside 0..23.
        .hour = @intCast(hour),
        // checked: the hour guard leaves total_secs in [0, 86399], so this is in [0, 59].
        .minute = @intCast(@divTrunc(@rem(total_secs, 3600), 60)),
        // checked: total_secs is in [0, 86399], so this is in [0, 59].
        .second = @intCast(@rem(total_secs, 60)),
        // checked: a remainder of a million is in (-1000000, 1000000), inside a c_int; a
        // negative one (usec in (-1000000, 0)) reaches Python time(), which refuses it.
        .micro = @intCast(@rem(usec, 1_000_000)),
        // PostgreSQL stores seconds WEST; negated in i64, where every i32 negates.
        .east_secs = -@as(i64, tz_offset),
    };
}

fn pgTimetzToPython(usec: i64, tz_offset: i32) ?*c.PyObject {
    // PostgreSQL's TIMETZ domain includes '24:00:00' (SELECT '24:00:00'::timetz),
    // which Python's time (hour 0..23) rejects — time(24,...) raises ValueError and
    // leaves the interpreter error indicator set. Mirror pgTimeToPyTime: for an
    // out-of-range hour, return the canonical ISO string with the zone suffix
    // (never touching Python time()) so no error state is set at all.
    const fields = timetzFields(usec, tz_offset) orelse {
        // bounded: TIMETZ_TEXT_MAX covers an ISO time and its zone suffix, and
        // writeIsoTimeTz refuses rather than writing a partial one.
        var sbuf: [pg_render.TIMETZ_TEXT_MAX]u8 = undefined;
        const txt = pg_render.writeIsoTimeTz(&sbuf, usec, tz_offset) orelse return null;
        return py.newString(txt);
    };
    // PostgreSQL stores seconds west; `fields.east_secs` is already east.
    const tz = timetzZone(fields.east_secs) orelse return null;
    defer c.Py_DecRef(tz);
    // time(hour, minute, second, microsecond, tzinfo=tz), through the C API
    // the keyword call ends in: no keyword dict (whose key is interned
    // through the interpreter's shared table per value) and no argument
    // parsing. `Time_FromTime` validates the fields exactly as `time()` does,
    // so a negative microsecond a hostile payload carries is refused with the
    // same ValueError.
    const api = c.PyDateTimeAPI.?;
    return api.*.Time_FromTime.?(fields.hour, fields.minute, fields.second, fields.micro, tz, api.*.TimeType);
}

// ── TIMETZ zones ────────────────────────────────────────────────────────────
//
// A TIMETZ value's tzinfo is `datetime.timezone(timedelta(seconds=east))`.
// Building that per value was two keyword calls and a fresh timezone object
// for every value of every row, and the offsets a column holds are a small
// set that repeats. So each whole-minute offset's timezone is built once,
// pinned, and published into a fixed table indexed by the offset; a value
// thereafter reads one immortal pointer, which no thread reference-counts.
//
// The table is bounded by PostgreSQL itself: a TIMETZ zone displacement is
// limited to ±15:59:59 (`TZDISP_LIMIT`), so every whole-minute offset a server
// sends is one of the 2 × 959 + 1 minutes in ±15:59. An offset with a seconds
// part (a local-mean-time zone, `+00:19:32`) is legal and rare; it gets a fresh
// timezone per value rather than a slot, which is what keeps the table at
// minute resolution — 1919 pointers — instead of one slot per second.
// `timezone` compares by its offset, so a seconds offset decodes to a value
// equal to `time(..., tzinfo=timezone(timedelta(hours=h, minutes=m,
// seconds=s)))` either way. An offset outside PostgreSQL's range (a payload no
// server sends) also takes the fresh path, where `timezone()` refuses one past
// ±24h with its own ValueError, as the keyword call did.
//
// Zero minutes is `timezone.utc` itself: `TimeZone_FromTimeZone` answers the
// UTC singleton for a zero offset with no name, as `timezone(timedelta(0))`
// does.

/// PostgreSQL's widest TIMETZ zone displacement, in whole minutes (15:59).
const TIMETZ_MAX_OFFSET_MINUTES: i64 = 15 * 60 + 59;
/// One slot per whole-minute offset in ±TIMETZ_MAX_OFFSET_MINUTES.
const TIMETZ_ZONE_SLOTS: usize = 2 * TIMETZ_MAX_OFFSET_MINUTES + 1;
// bounded: TIMETZ_ZONE_SLOTS is every whole-minute offset PostgreSQL's
// TZDISP_LIMIT admits; timetzZone indexes it only after checking the minute
// count is inside ±TIMETZ_MAX_OFFSET_MINUTES.
var timetz_zones: [TIMETZ_ZONE_SLOTS]?*c.PyObject = @splat(null);
/// Who fills a slot: the one thread whose compare-and-swap claims it builds,
/// pins and stores that slot's timezone, so each is built and pinned exactly
/// once. Nothing is held while it builds — building a timezone is Python work,
/// and a native lock held across Python can deadlock a stop-the-world pause
/// (see `initPythonTypes`) — and nobody waits for it: a thread that finds the
/// slot claimed but not yet filled builds an ordinary timezone of its own,
/// equal to the pinned one, for that one value.
// bounded: one flag per TIMETZ_ZONE_SLOTS slot, indexed by timetzZoneSlot.
var timetz_zone_claims: [TIMETZ_ZONE_SLOTS]std.atomic.Value(bool) = @splat(.init(false));

/// A new `datetime.timezone` for `east_secs` seconds east of UTC — the object
/// `timezone(timedelta(seconds=east_secs))` makes, refusals included.
fn newFixedZone(east_secs: i64) ?*c.PyObject {
    const api = c.PyDateTimeAPI.?;
    // Split into days and seconds so every i32 offset a payload can carry
    // fits the C ints the constructor takes; `timezone()` then refuses one
    // past ±24h exactly as it refuses that timedelta.
    const delta = api.*.Delta_FromDelta.?(
        // checked: east_secs is a negated i32, so this quotient is within ±24856.
        @intCast(@divFloor(east_secs, 86_400)),
        // checked: @mod with a positive divisor is in [0, 86399].
        @intCast(@mod(east_secs, 86_400)),
        0,
        1,
        api.*.DeltaType,
    ) orelse return null;
    defer c.Py_DecRef(delta);
    return api.*.TimeZone_FromTimeZone.?(delta, null);
}

/// The `timetz_zones` slot of a whole-minute offset inside PostgreSQL's
/// range, or null for an offset with a seconds part or one past ±15:59.
fn timetzZoneSlot(east_secs: i64) ?usize {
    if (@rem(east_secs, 60) != 0) return null;
    const minutes = @divTrunc(east_secs, 60);
    if (minutes < -TIMETZ_MAX_OFFSET_MINUTES or minutes > TIMETZ_MAX_OFFSET_MINUTES) return null;
    // checked: the line above bounds minutes to ±TIMETZ_MAX_OFFSET_MINUTES, so this is in
    // [0, TIMETZ_ZONE_SLOTS).
    return @intCast(minutes + TIMETZ_MAX_OFFSET_MINUTES);
}

/// The tzinfo a TIMETZ value with `east_secs` seconds east of UTC carries, as
/// a new reference — for a whole-minute offset inside PostgreSQL's range, the
/// pinned timezone from the table, whose reference counting is a no-op.
fn timetzZone(east_secs: i64) ?*c.PyObject {
    const idx = timetzZoneSlot(east_secs) orelse return newFixedZone(east_secs);
    if (@atomicLoad(?*c.PyObject, &timetz_zones[idx], .acquire)) |zone| return py.incref(zone);
    // Claimed by another thread that is still building it: this value gets an
    // ordinary timezone of its own rather than a wait.
    if (timetz_zone_claims[idx].cmpxchgStrong(false, true, .acq_rel, .acquire) != null) {
        return newFixedZone(east_secs);
    }
    const zone = newFixedZone(east_secs) orelse {
        // Unclaimed again, so a later value retries the slot.
        timetz_zone_claims[idx].store(false, .release);
        return null;
    };
    // Pinned before it is published, while this thread is its only holder:
    // every reader after the store sees an immortal object.
    lifetime.pin(zone);
    @atomicStore(?*c.PyObject, &timetz_zones[idx], zone, .release);
    return py.incref(zone);
}

/// Convert PostgreSQL MONEY binary (int64 cents) to Python Decimal.
fn pgMoneyToDecimal(data: []const u8) ?*c.PyObject {
    const cls = py_decimal_cls orelse return null;
    if (data.len != 8) return null;
    const cents = std.mem.readInt(i64, data[0..8], .big);
    // bounded: the decimal form of a MONEY value is at most a sign, twenty digits, a point and
    // two more; pgMoneyToStr refuses rather than overruns.
    var buf: [32]u8 = undefined;
    // Shared renderer derives the sign from cents<0 so -1..-99 cents keep it.
    const s = pg_render.pgMoneyToStr(cents, &buf) orelse return null;
    const py_str = py.newString(s) orelse return null;
    defer c.Py_DecRef(py_str);
    const args = c.PyTuple_Pack(1, py_str) orelse return null;
    defer c.Py_DecRef(args);
    return c.PyObject_Call(cls, args, null);
}

/// A count or length the PostgreSQL wire declared, as a usize this process may
/// act on — or null, meaning the value is malformed and the column has no
/// answer.
///
/// Every count in a binary column value is an i32 the SERVER chose, and
/// `@intCast` of a negative one is about eighteen quintillion in ReleaseFast.
/// That number then goes into an `offset + len > data.len` test, which wraps
/// and PASSES, and from there into a slice expression that reads far past the
/// payload: a segfault if the process is lucky, and this process's heap handed
/// back inside a Python string if it is not. `max` is what the payload the
/// count arrived with can actually hold, so a value claiming more than it
/// brought is refused before any of that.
fn wireCount(raw: i32, max: usize) ?usize {
    if (raw < 0) return null;
    // checked: raw was confirmed non-negative on the line above.
    const n: usize = @intCast(raw);
    if (n > max) return null;
    return n;
}

/// Convert PostgreSQL BIT/VARBIT binary to Python int: `B'10110011'` → 179.
/// The bits are read by `pg_render.bitCount`/`writeBitDigits`, the reader both
/// JSON writers use, so a header claiming more bits than its payload carries
/// is a decode failure here as it is there — never an answer of 0, which reads
/// as a value the server sent.
fn pgBitToPython(data: []const u8) ?*c.PyObject {
    const nbits = pg_render.bitCount(data) orelse return null;
    if (nbits == 0) return c.PyLong_FromLong(0);

    // Build null-terminated binary digit string for PyLong_FromString base 2
    var buf = allocator.alloc(u8, nbits + 1) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer allocator.free(buf);
    pg_render.writeBitDigits(data, nbits, buf[0..nbits]);
    buf[nbits] = 0; // null terminate
    return c.PyLong_FromString(buf.ptr, null, 2);
}

/// Convert PostgreSQL TSVECTOR binary to Python list[tuple[str, list[int]]].
/// Binary: 4 bytes num_lexemes, then per lexeme: null-terminated string + 2 bytes num_positions + 2*num_positions bytes.
/// Each position word: bits 0-13 = position (1-based), bits 14-15 = weight (0=D, 1=C, 2=B, 3=A).
/// Returns: [("lexeme", [pos1, pos2, ...]), ...]
fn pgTsvectorToPython(data: []const u8) ?*c.PyObject {
    // The lexemes are read through the same reader the JSON renderer uses, so
    // the two accept and refuse exactly the same payloads.
    var it = pg.types.tsearch.TsvectorIter.init(data);
    // The list's size comes from the reader's bounded count; a header the
    // payload cannot hold counts none, and its first `next` fails the column.
    const py_list = py.newList(it.count()) orelse return null;

    // The list is created at its full length, so every slot must be filled: a
    // slot left NULL is not a Python value at all. Every path that cannot fill
    // the next slot drops the whole list and fails the column.
    var li: usize = 0;
    while (true) {
        const lx = (it.next() catch {
            c.Py_DecRef(py_list);
            return null;
        }) orelse break;
        const npos = lx.positionCount();
        const pos_list = py.newList(npos) orelse {
            c.Py_DecRef(py_list);
            return null;
        };
        for (0..npos) |pi| {
            // checked: a position is a fourteen-bit field, at most 16383 — inside a c_long.
            const py_pos = c.PyLong_FromLong(@intCast(lx.position(pi))) orelse {
                c.Py_DecRef(pos_list);
                c.Py_DecRef(py_list);
                return null;
            };
            // checked: the index runs below the length the list was just created with.
            _ = c.PyList_SetItem(pos_list, @intCast(pi), py_pos);
        }
        const py_lexeme = py.newString(lx.lexeme) orelse {
            c.Py_DecRef(pos_list);
            c.Py_DecRef(py_list);
            return null;
        };
        const tup = c.PyTuple_Pack(2, py_lexeme, pos_list) orelse {
            c.Py_DecRef(py_lexeme);
            c.Py_DecRef(pos_list);
            c.Py_DecRef(py_list);
            return null;
        };
        c.Py_DecRef(py_lexeme);
        c.Py_DecRef(pos_list);
        // checked: the reader yields at most the count the list was created with.
        _ = c.PyList_SetItem(py_list, @intCast(li), tup);
        li += 1;
    }
    return py_list;
}

/// The version byte `jsonpath_send` writes before a path's text.
const JSONPATH_VERSION: u8 = 1;

/// Convert PostgreSQL TSQUERY binary to Python str — the text `q::text` gives
/// in the session's client encoding, `encoding`.
fn pgTsqueryToPython(data: []const u8, encoding: pg.types.ClientEncoding) ?*c.PyObject {
    // Rendered by the reader the JSON renderer shares, into a buffer that
    // grows with the query — a fixed one cut a long query's text short and
    // answered the prefix as the whole query.
    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(allocator);
    // A payload that is not a tsquery answers null with no exception of its
    // own; the row loop raises the column's decode failure for it.
    pg.types.tsearch.renderTsquery(allocator, data, encoding, pg.types.tsearch.ListSink{ .alloc = allocator, .list = &out }) catch |err| {
        if (err == error.OutOfMemory) _ = c.PyErr_NoMemory();
        return null;
    };
    return py.newString(out.items);
}

/// Convert PostgreSQL MACADDR (6 bytes) / MACADDR8 (8 bytes) to a Python str
/// in canonical colon-hex form (matches PG ::text and psycopg's str form).
fn pgMacaddrToPython(data: []const u8) ?*c.PyObject {
    // bounded: the fixed-width textual form written into it - a MAC address, or an LSN as two
    // hexadecimal halves - and bufPrint refuses rather than writing a partial one.
    var buf: [24]u8 = undefined;
    const s = pg_render.pgMacaddrToStr(data, &buf) orelse return null;
    return py.newString(s);
}

/// Convert PostgreSQL HSTORE binary to Python dict.
/// Binary format: int32 num_pairs, then per pair: int32 key_len + key + int32 val_len + val
fn pgHstoreToPyDict(data: []const u8) ?*c.PyObject {
    // Read through the reader the JSON renderer shares, so both stop and fail
    // on exactly the same payloads.
    var it = pg.types.tsearch.HstoreIter.init(data);
    const dict = py.newDict() orelse return null;
    while (true) {
        const pair = (it.next() catch {
            c.Py_DecRef(dict);
            return null;
        }) orelse break;
        const key = py.newString(pair.key) orelse {
            c.Py_DecRef(dict);
            return null;
        };
        const val = if (pair.value) |v| py.newString(v) orelse {
            c.Py_DecRef(key);
            c.Py_DecRef(dict);
            return null;
        } else py.pyNone();
        if (c.PyDict_SetItem(dict, key, val) != 0) {
            c.Py_DecRef(key);
            c.Py_DecRef(val);
            c.Py_DecRef(dict);
            return null;
        }
        c.Py_DecRef(key);
        c.Py_DecRef(val);
    }
    return dict;
}

// Extension type OIDs (pgvector's `vector`, hstore's `hstore`) and the types
// a database numbers for itself (an enum, citext, their arrays) are the
// DATABASE's, so they live on each pool — see pg.types.ExtensionOids and
// pg.types.catalog.

// Query timeout — stored globally so new pool connections get SET statement_timeout.
// 0 = no timeout (PostgreSQL default). Set via _db_configure(conn_str, pool_size, connect_timeout, query_timeout).
var stored_query_timeout_ms: c_int = 0;

/// Record an enum and its array type on `pool`, whose database numbered them:
/// the enum's values are labels, text in the session's encoding, and its
/// array's elements are those labels. False — with MemoryError set — when the
/// snapshot could not be rebuilt.
fn publishEnumTypes(pool: *pg.Pool, entries: []const pg.types.catalog.Entry) bool {
    pool.publishTypes(entries) catch {
        _ = c.PyErr_NoMemory();
        return false;
    };
    return true;
}

/// The catalogue entries an enum type and its array type add.
fn enumEntries(enum_oid: i32, array_oid: i32, out: *[2]pg.types.catalog.Entry) []const pg.types.catalog.Entry {
    out[0] = .{ .oid = enum_oid, .type = .{ .class = .text } };
    if (array_oid == 0) return out[0..1];
    out[1] = .{ .oid = array_oid, .type = .{ .class = .array, .elem = .text } };
    return out[0..2];
}

/// The join that finds a type which is a MEMBER of an extension — recorded in
/// pg_depend with deptype 'e' against that extension — never merely a type of
/// that name.
const EXTENSION_TYPE_JOIN = "FROM pg_catalog.pg_extension e " ++
    "JOIN pg_catalog.pg_depend d ON d.refclassid = 'pg_catalog.pg_extension'::pg_catalog.regclass " ++
    "AND d.refobjid = e.oid AND d.deptype = 'e' " ++
    "AND d.classid = 'pg_catalog.pg_type'::pg_catalog.regclass " ++
    "JOIN pg_catalog.pg_type t ON t.oid = d.objid ";

/// The catalogue query behind `extensionTypeOid`: the type named `type_name`
/// that extension `ext_name` owns.
fn extensionTypeSql(comptime ext_name: []const u8, comptime type_name: []const u8) []const u8 {
    return "SELECT t.oid::integer " ++ EXTENSION_TYPE_JOIN ++
        "WHERE e.extname = '" ++ ext_name ++ "' AND t.typname = '" ++ type_name ++ "'";
}

/// Both extension types a pool decodes natively — pgvector's `vector`, then
/// hstore's `hstore` — in ONE row: each column the type's OID, or 0 when its
/// extension is not installed. Opening a pool used to read them as two
/// statements, each a Parse/Describe round trip and a Bind/Execute round trip
/// on a connection just made, and under load those four round trips were the
/// largest single cost of a pool open. The aggregate always answers exactly
/// one row, so "not installed" is a 0 here exactly as it was a missing row in
/// the single-type query.
const EXTENSION_TYPES_SQL = "SELECT " ++
    "coalesce(max(t.oid::integer) FILTER (WHERE e.extname = 'vector' AND t.typname = 'vector'), 0), " ++
    "coalesce(max(t.oid::integer) FILTER (WHERE e.extname = 'hstore' AND t.typname = 'hstore'), 0) " ++
    EXTENSION_TYPE_JOIN ++
    "WHERE e.extname IN ('vector', 'hstore')";

/// The OIDs one catalogue statement answers in its first row, one per column:
/// all 0 when it answers no row, null — with the driver's error set, prefixed
/// by `what` — when the catalogue could not be read.
///
/// Types are resolved through their extension rather than by name, because a
/// name is not an identity: `typname = 'vector'` matches a `vector` type or
/// domain in ANY schema, and with two of them the first row the catalogue
/// happened to return was registered — after which every real pgvector column
/// decoded through the fallback as text, and every column of the impostor
/// type through the vector decoder. And a catalogue read that FAILS is not an
/// extension that is absent: answering 0 for it left every value of the type
/// undecoded for the life of the process with nothing to say why.
///
/// The lookup runs as part of opening a pool, so it runs under the pool's
/// connect budget: every read of it must finish by the deadline set here. A
/// query is otherwise read with no receive timeout at all (`startFlow(null)`
/// clears one), and with no statement_timeout configured a catalogue read that
/// never came back held the pool open — and the caller of `Database.connect`
/// — for as long as the server stayed silent.
fn catalogueOids(conn: *pg.Conn, comptime sql: []const u8, comptime n: usize, comptime what: []const u8) ?[n]i32 {
    const budget_ms: u32 = if (conn._pool) |pool| pool._opts.auth.timeout else 10_000;
    conn._reader.setDeadline(pg.nanoTimestamp() + @as(i128, budget_ms) * std.time.ns_per_ms);
    defer conn._reader.clearDeadline();
    var result = conn.query(sql, .{}) catch |err| {
        if (err == error.SocketTimedOut) {
            py.setDbError(SQLSTATE_CONNECTION_FAILURE, "", what ++ ": the catalogue did not answer within the {d}ms connect budget [SQL: {s}]", .{ budget_ms, sql });
            return null;
        }
        setPgError(conn, what ++ ": reading pg_extension failed", sql);
        return null;
    };
    defer result.deinit();
    // bounded: n is the column count of a statement written out at compile
    // time, and the row loop below indexes this array by that same n.
    var oids: [n]i32 = @splat(0);
    const row_opt = result.next() catch |err| {
        if (err == error.SocketTimedOut) {
            py.setDbError(SQLSTATE_CONNECTION_FAILURE, "", what ++ ": the catalogue did not answer within the {d}ms connect budget [SQL: {s}]", .{ budget_ms, sql });
            return null;
        }
        setPgError(conn, what ++ ": reading pg_extension failed", sql);
        return null;
    };
    if (row_opt) |row| {
        inline for (0..n) |i| {
            oids[i] = row.get(i32, i) catch {
                recoverAfterRowError(result, conn);
                py.setError(what ++ ": the catalogue answered a type OID that is not an integer", .{});
                return null;
            };
        }
    }
    // Drain remaining rows so connection returns to idle state
    result.drain() catch {
        setPgError(conn, what ++ ": draining pg_extension failed", sql);
        return null;
    };
    return oids;
}

/// The OID of the type `type_name` that extension `ext_name` owns in the
/// connected database: 0 when the extension is not installed there, null when
/// the catalogue could not be read (see `catalogueOids`).
fn extensionTypeOid(conn: *pg.Conn, comptime ext_name: []const u8, comptime type_name: []const u8, comptime what: []const u8) ?i32 {
    const oids = catalogueOids(conn, comptime extensionTypeSql(ext_name, type_name), 1, what) orelse return null;
    return oids[0];
}

/// _db_register_extension_types(pool_handle) — resolve the pgvector and hstore
/// type OIDs in one catalogue read and register both on the pool. Returns
/// `(vector_oid, hstore_oid)`, each 0 when its extension is not installed;
/// raises when the catalogue cannot be read. This is what opening a pool runs;
/// `_db_register_vector` / `_db_register_hstore` re-read one type after a
/// `CREATE EXTENSION` on a pool already open.
pub fn db_register_extension_types(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &pool_handle) == 0) return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("register_extension_types: no connection available");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    const oids = catalogueOids(conn, EXTENSION_TYPES_SQL, 2, "register_extension_types") orelse return null;
    // On this pool, for the reason given in db_register_hstore — and recorded
    // even when 0.
    const pool = conn._pool orelse {
        py.setError("register_extension_types: the connection belongs to no pool", .{});
        return null;
    };
    pool.setVectorOid(oids[0]);
    pool.setHstoreOid(oids[1]);
    trace("db_register_extension_types: vector={d} hstore={d}", .{ oids[0], oids[1] });
    const vector_py = py.newInt(@as(i64, oids[0])) orelse return null;
    defer c.Py_DecRef(vector_py);
    const hstore_py = py.newInt(@as(i64, oids[1])) orelse return null;
    defer c.Py_DecRef(hstore_py);
    // PyTuple_Pack takes its own reference to each item.
    return c.PyTuple_Pack(2, vector_py, hstore_py);
}

/// _db_register_hstore(pool_handle) — resolve the hstore extension's type OID
/// and register it. Returns the OID, 0 when hstore is not installed in the
/// connected database; raises when the catalogue cannot be read.
/// _test_resolver_stall(ms) — TEST-ONLY: while `ms` is nonzero, every hostname
/// lookup on the connect path answers nothing for `ms` milliseconds and then
/// fails, standing in for a name service that does not answer. 0 restores the
/// real resolver. Returns the number of hostname lookups the connect path has
/// started in this process, so a test proves an address literal or
/// `localhost` never reached the resolver by that count not moving.
pub fn test_resolver_stall(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var ms: c_uint = 0;
    if (c.PyArg_ParseTuple(args, "I", &ms) == 0) return null;
    pg.stream.resolver_stall_ms.store(ms, .release);
    return c.PyLong_FromUnsignedLongLong(pg.stream.resolver_lookups.load(.monotonic));
}

/// _test_gss_mechanism(mode) — TEST-ONLY: which GSSAPI mechanism the driver
/// uses (`pg/gss.zig` `Mechanism`): "system" (the host's library, every real
/// process), "fake" (the in-process stand-in a scripted server drives without
/// a KDC), "fake-no-credentials" (the stand-in with no credential cache),
/// "missing" (a host with no GSSAPI library). Returns the mode it replaced.
/// Setting it also forgets a reused "no credentials" answer.
pub fn test_gss_mechanism(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var mode_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "s", &mode_c) == 0) return null;
    const mode = std.mem.span(mode_c);
    // bounded: the four modes, written out here.
    const names = [_][]const u8{ "system", "fake", "fake-no-credentials", "missing" };
    for (names, 0..) |name, i| {
        if (std.mem.eql(u8, mode, name)) {
            // checked: i is below names.len (4), inside a u8.
            const before = pg.gss.test_mechanism.swap(@intCast(i), .acq_rel);
            // A test that sets the mechanism asks its next connection the
            // credential question afresh.
            pg.gss.forgetNoCredentials();
            // checked: the swap returned a value this function stored, below names.len.
            return py.newString(names[before]);
        }
    }
    py.setValueError("_test_gss_mechanism: mode {s} is not system, fake, fake-no-credentials or missing", .{mode});
    return null;
}

// ── Query cancellation (pg/cancel.zig) ─────────────────────────────────────

/// _db_cancel_begin() -> int: start a cancellable operation on this thread;
/// the token `_db_cancel` takes (0: this thread can have no record, and the
/// operation is not cancellable server-side).
pub fn db_cancel_begin(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromUnsignedLongLong(pg.cancel.beginOp());
}

/// _db_cancel_end() -> None: end this thread's cancellable operation, after
/// a cancel being sent for it is resolved.
pub fn db_cancel_end(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    pg.cancel.endOp();
    return py.pyNone();
}

/// _db_cancel(token) -> str: cancel the operation `token` names, from any
/// thread: "sent" (a CancelRequest went to the server of the statement in
/// flight, which closed the cancel connection), "pending" (no statement was
/// in flight; the operation's next one is refused, never sent), "finished"
/// (the operation is over). A request that could not be delivered raises,
/// naming why.
pub fn db_cancel(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var token: c_ulonglong = 0;
    if (c.PyArg_ParseTuple(args, "K", &token) == 0) return null;
    pg.tls.clearFailure();
    const outcome = pg.cancel.cancel(allocator, token) catch |err| {
        const why = pg.tls.takeFailure();
        py.setDbError(
            SQLSTATE_CONNECTION_FAILURE,
            "",
            "the cancel request could not be delivered (err={s}{s}{s}); the statement runs on until it ends or its statement_timeout",
            .{ @errorName(err), if (why != null) ": " else "", if (why) |*w| w.text() else "" },
        );
        return null;
    };
    return py.newString(@tagName(outcome));
}

/// _db_cancel_stats() -> dict: the cancellation counters since the process
/// began (sent, pending, finished, failed, refused_statements,
/// waited_for_cancel, records_exhausted).
pub fn db_cancel_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const st = pg.cancel.stats();
    const out = c.PyDict_New() orelse return null;
    inline for (@typeInfo(pg.cancel.Stats).@"struct".field_names) |name| {
        if (!py.dictSetStringOwned(out, name, c.PyLong_FromUnsignedLongLong(@field(st, name)))) {
            c.Py_DecRef(out);
            return null;
        }
    }
    return out;
}

/// TEST-ONLY: _test_cancel_hold(ms) -> None: a cancel that has decided to send
/// waits ms first, holding its operation's record (0 = no wait).
pub fn test_cancel_hold(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var ms: c_uint = 0;
    if (c.PyArg_ParseTuple(args, "I", &ms) == 0) return null;
    pg.cancel.test_hold_ms.store(ms, .release);
    return py.pyNone();
}

pub fn db_register_hstore(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &pool_handle) == 0) return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("register_hstore: no connection available");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    const oid_val = extensionTypeOid(conn, "hstore", "hstore", "register_hstore") orelse return null;
    // Recorded on this pool — the database it points at is the one that
    // assigned the OID — and recorded even when it is 0, so a pool whose
    // database has dropped the extension stops decoding a number that may now
    // be another type's.
    const pool = conn._pool orelse {
        py.setError("register_hstore: the connection belongs to no pool", .{});
        return null;
    };
    pool.setHstoreOid(oid_val);
    trace("db_register_hstore: oid={d}", .{oid_val});
    return py.newInt(@as(i64, oid_val));
}

/// _db_register_vector(pool_handle) — resolve the pgvector extension's
/// `vector` type OID and register it on the pool, so binary vector results
/// from that pool's database decode via SIMD. Returns the OID, 0 when pgvector is
/// not installed in the connected database; raises when the catalogue cannot
/// be read.
pub fn db_register_vector(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &pool_handle) == 0) return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("register_vector: no connection available");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    const oid_val = extensionTypeOid(conn, "vector", "vector", "register_vector") orelse return null;
    // On this pool, for the reason given in db_register_hstore.
    const pool = conn._pool orelse {
        py.setError("register_vector: the connection belongs to no pool", .{});
        return null;
    };
    pool.setVectorOid(oid_val);
    trace("db_register_vector: oid={d}", .{oid_val});
    return py.newInt(@as(i64, oid_val));
}

/// _db_register_enum(pool_handle, type_name) — query pg_type + pg_enum for a custom enum type.
/// Returns the OID on success, 0 if type not found.
/// Re-registering an existing type updates its labels (safe for ALTER TYPE ADD VALUE).
pub fn db_register_enum(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var type_name: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ls", &pool_handle, &type_name) == 0) return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("register_enum: no connection available");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    const tname = std.mem.span(type_name);
    trace("db_register_enum: type='{s}' pool_handle={d} conn_state={}", .{ tname, pool_handle, conn._state });

    // 1. Get the enum's OID and its array type OID from pg_type
    const oid_sql = "SELECT t.oid::integer, COALESCE(t.typarray::integer, 0) FROM pg_type t WHERE t.typname = $1 AND t.typtype = 'e'";
    var enum_oid: i32 = 0;
    var array_oid: i32 = 0;
    {
        var oid_result = conn.query(oid_sql, .{tname}) catch |err| {
            trace("db_register_enum: pg_type query failed: {}", .{err});
            return py.newInt(0);
        };

        const oid_row = (oid_result.next() catch |err| {
            trace("db_register_enum: next() failed: {}", .{err});
            oid_result.deinit();
            return py.newInt(0);
        }) orelse {
            trace("db_register_enum: type '{s}' not found in pg_type", .{tname});
            oid_result.deinit();
            return py.newInt(0);
        };
        enum_oid = oid_row.get(i32, 0) catch {
            oid_result.deinit();
            return py.newInt(0);
        };
        array_oid = oid_row.get(i32, 1) catch 0;

        // Drain remaining rows to ensure result is fully consumed. A drain that
        // FAILS leaves the connection mid-result, so it is reported rather than
        // swallowed: the next caller on this thread would otherwise inherit a
        // desynced connection with nothing saying why.
        while (true) {
            const more = oid_result.next() catch {
                oid_result.deinit();
                setPgError(conn, "register_enum: reading pg_type failed", oid_sql);
                return null;
            };
            if (more == null) break;
        }
        oid_result.deinit();
    }

    trace("db_register_enum: enum_oid={d} array_oid={d} conn_state={}", .{ enum_oid, array_oid, conn._state });

    // On this pool: the OID is the one its database assigned, and another
    // database may have given the same number to an unrelated type.
    const pool = conn._pool orelse {
        py.setError("register_enum: the connection belongs to no pool", .{});
        return null;
    };
    // bounded: an enum type and its array type, the two entries enumEntries writes.
    var entries: [2]pg.types.catalog.Entry = undefined;
    if (!publishEnumTypes(pool, enumEntries(enum_oid, array_oid, &entries))) return null;
    trace("db_register_enum: registered type='{s}' oid={d} array_oid={d}", .{ tname, enum_oid, array_oid });
    return py.newInt(@as(i64, enum_oid));
}

/// End an enum discovery whose current row could not be read: drop the dict
/// built so far, drain the rest of the result so the connection is left idle,
/// and raise against the column that failed — keeping whatever the label parse
/// may already have raised as the cause. Always answers null.
fn listEnumsRowFailed(py_dict: *c.PyObject, result: *pg.Result, conn: *pg.Conn, ci: usize) ?*c.PyObject {
    c.Py_DecRef(py_dict);
    recoverAfterRowError(result, conn);
    return raiseDecodeFailure(&.{ "oid", "typname", "typarray", "enumlabels" }, ci, 0);
}

/// _db_list_enums(pool_handle) — discover and auto-register ALL enum types in the database.
/// Returns a Python dict: {type_name: [label1, label2, ...]}
pub fn db_list_enums(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &pool_handle) == 0) return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("list_enums: no connection available");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Query all enum types with their labels in one shot
    const sql =
        \\SELECT t.oid::integer, t.typname, COALESCE(t.typarray::integer, 0),
        \\       array_agg(e.enumlabel ORDER BY e.enumsortorder)::text
        \\FROM pg_type t
        \\JOIN pg_enum e ON e.enumtypid = t.oid
        \\WHERE t.typtype = 'e'
        \\GROUP BY t.oid, t.typname
        \\ORDER BY t.typname
    ;

    var result = conn.query(sql, .{}) catch {
        py.setError("list_enums: failed to query enum types", .{});
        return null;
    };
    defer result.deinit();

    const pool = conn._pool orelse {
        py.setError("list_enums: the connection belongs to no pool", .{});
        return null;
    };
    const py_dict = c.PyDict_New() orelse return null;
    // Every discovered enum and its array, published on the pool once the
    // whole discovery has been read.
    var entries: std.ArrayList(pg.types.catalog.Entry) = .empty;
    defer entries.deinit(allocator);

    // A discovery that stopped early is worse than one that failed: the caller
    // registers exactly the types this dict names, so a stream that broke after
    // three of forty types leaves the other thirty-seven undecodable, and the
    // caller was told the database has three. Every failure ends the call with
    // an exception instead.
    while (true) {
        const next_row = result.next() catch {
            c.Py_DecRef(py_dict);
            setPgError(conn, "list_enums: reading enum types failed", sql);
            return null;
        };
        const row = next_row orelse break;
        const enum_oid = row.get(i32, 0) catch return listEnumsRowFailed(py_dict, result, conn, 0);
        const type_name = row.get([]const u8, 1) catch return listEnumsRowFailed(py_dict, result, conn, 1);
        const array_oid = row.get(i32, 2) catch 0;
        const labels_text = row.get([]const u8, 3) catch return listEnumsRowFailed(py_dict, result, conn, 3);

        // Parse PostgreSQL array text format: {label1,label2,label3}
        const py_labels = parseEnumArrayText(labels_text) orelse
            return listEnumsRowFailed(py_dict, result, conn, 3);

        const py_key = py.newString(type_name) orelse {
            c.Py_DecRef(py_labels);
            return listEnumsRowFailed(py_dict, result, conn, 1);
        };
        _ = c.PyDict_SetItem(py_dict, py_key, py_labels);
        c.Py_DecRef(py_key);
        c.Py_DecRef(py_labels);

        // bounded: an enum type and its array type, the two entries enumEntries writes.
        var pair: [2]pg.types.catalog.Entry = undefined;
        // bounded: enumEntries returns a slice of `pair` of at most its two entries, and the
        // growable list it is appended to is sized by the allocator.
        entries.appendSlice(allocator, enumEntries(enum_oid, array_oid, &pair)) catch {
            c.Py_DecRef(py_dict);
            recoverAfterRowError(result, conn);
            _ = c.PyErr_NoMemory();
            return null;
        };
    }

    if (!publishEnumTypes(pool, entries.items)) {
        c.Py_DecRef(py_dict);
        return null;
    }
    return py_dict;
}

/// One step of a walk over an array literal's elements.
const ArrayTextStep = struct {
    /// Where the next element begins.
    next: usize,
    /// Whether a separator was consumed, so another element follows.
    more: bool,
};

/// Decode the array-literal element that begins at `start` into `out`.
///
/// PostgreSQL's `array_out` quotes an element with `"` whenever it is empty or
/// carries a brace, a comma, a quote, a backslash, whitespace, or the word
/// NULL, and escapes `"` and `\` inside the quotes with a backslash. Splitting
/// on every comma instead read `{happy,"in progress"}` — an enum with a space
/// in a label, which is ordinary — as the two labels `happy` and `"in`, and the
/// registry then held labels no column will ever produce.
fn decodeArrayTextElement(
    inner: []const u8,
    start: usize,
    out: *std.ArrayList(u8),
    alloc: std.mem.Allocator,
) ?ArrayTextStep {
    out.clearRetainingCapacity();
    var i = start;
    if (i < inner.len and inner[i] == '"') {
        i += 1;
        // bounded: the loop condition is re-tested after every advance, and the
        // two-byte escape step checks its second byte is there before taking it.
        while (i < inner.len) {
            const ch = inner[i];
            if (ch == '\\') {
                if (i + 1 >= inner.len) return null;
                out.append(alloc, inner[i + 1]) catch return null;
                i += 2;
                continue;
            }
            if (ch == '"') {
                i += 1;
                break;
            }
            out.append(alloc, ch) catch return null;
            i += 1;
        }
    } else {
        while (i < inner.len and inner[i] != ',') {
            out.append(alloc, inner[i]) catch return null;
            i += 1;
        }
    }
    if (i < inner.len and inner[i] == ',') return .{ .next = i + 1, .more = true };
    return .{ .next = i, .more = false };
}

/// Parse PostgreSQL text array format {a,b,c} into Python list of strings.
///
/// One caller, and it is not the row-decode path: `list_enums` asks the
/// catalogue for `array_agg(e.enumlabel …)::text`, so the column IS a text
/// array literal and arrives as those bytes. A query result column never is.
/// Every enum and enum-array column this driver reads is requested in BINARY
/// format — `resultEncodingFor` answers `binary_encoding` for an OID it does
/// not know, which is every custom enum and every enum array, and the one
/// type it names that asks for text is `text` itself, whose two formats are
/// the same bytes — and a binary array begins with a big-endian i32 dimension
/// count, so its first byte is 0x00 and never `{`. The two row decoders used to dispatch on that byte before
/// handing the value to the binary array decoder; the branch could not be
/// taken, and a decoder with a dead second personality invites a caller that
/// believes both work.
fn parseEnumArrayText(text: []const u8) ?*c.PyObject {
    if (text.len < 2 or text[0] != '{' or text[text.len - 1] != '}') return null;
    const inner = text[1 .. text.len - 1];

    const py_list = c.PyList_New(0) orelse return null;
    if (inner.len == 0) return py_list;

    var element: std.ArrayList(u8) = .empty;
    defer element.deinit(allocator);
    var pos: usize = 0;
    while (true) {
        const step = decodeArrayTextElement(inner, pos, &element, allocator) orelse {
            c.Py_DecRef(py_list);
            return null;
        };
        const py_str = py.newString(element.items) orelse {
            c.Py_DecRef(py_list);
            return null;
        };
        const rc = c.PyList_Append(py_list, py_str);
        c.Py_DecRef(py_str);
        if (rc != 0) {
            c.Py_DecRef(py_list);
            return null;
        }
        pos = step.next;
        if (!step.more) break;
    }
    return py_list;
}

// Prepared statement name cache: SQL text hash → "hd_N" name string.
// pg.zig caches prepared statements per connection by name — subsequent calls
// with the same name skip Parse (query planning) and go straight to Bind+Execute.
// THREAD SAFETY: protected by prep_stmt_mutex. Required because
// Python 3.14t free-threaded mode has real OS threads competing concurrently.
// SIZE BOUND: evicts oldest entries when exceeding PREP_STMT_CACHE_MAX to prevent
// unbounded memory growth from dynamic SQL patterns.
const PREP_STMT_CACHE_MAX: usize = 4096;
var prep_stmt_cache: ?std.AutoHashMap(u64, []const u8) = null;
// u64, not u32: a name is never minted twice in the life of the process. A
// connection's statement cache is keyed by NAME alone (pg/conn.zig queryOpts
// takes a cache hit on the name without comparing SQL), and a statement that
// stays hot is never evicted from it — so a counter that wrapped would hand
// "hd_0" to new SQL while the connection still holds "hd_0" for the old SQL,
// and every execution of the new SQL would run the old statement. At one
// name per nanosecond a u64 lasts 584 years.
var prep_stmt_counter: std.atomic.Value(u64) = std.atomic.Value(u64).init(0);
var prep_stmt_mutex: py.Mutex = .{};

// Prepared statement cache statistics (atomic — readable without lock)
// Sharded (see metrics_py.ShardedCount): hits/misses are bumped by EVERY
// worker on EVERY statement — at high qps a single shared atomic here is a
// cross-core cache-line ping-pong on the query hot path. Scatter on write,
// gather on the stats read.
var prep_stmt_hits: metrics.ShardedCount = .{};
var prep_stmt_misses: metrics.ShardedCount = .{};
var prep_stmt_evictions: metrics.ShardedCount = .{};

/// Get the prepared statement cache. Caller MUST hold prep_stmt_mutex.
fn getPrepStmtCache() *std.AutoHashMap(u64, []const u8) {
    if (prep_stmt_cache) |*pc| return pc;
    prep_stmt_cache = std.AutoHashMap(u64, []const u8).init(allocator);
    return &prep_stmt_cache.?;
}

/// Clear the prepared statement name cache.
/// Must be called after DDL operations (ALTER, CREATE, DROP) that change
/// table schemas, because cached prepared statements have stale result types.
pub fn db_clear_stmt_cache(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // Lock both mutexes to safely clear caches under concurrent access.
    // NOTE: Do NOT reset prep_stmt_counter. The counter must be monotonically
    // increasing because prepared statements with old names still exist on the
    // PostgreSQL connection. If we restart at 0, getPreparedName generates "hd_0"
    // again, pg.zig sees "hd_0" already exists on the connection, skips Parse,
    // and executes the WRONG cached query.
    {
        prep_stmt_mutex.lock();
        defer prep_stmt_mutex.unlock();
        if (prep_stmt_cache) |*cache| {
            var it = cache.iterator();
            while (it.next()) |entry| {
                allocator.free(entry.value_ptr.*);
            }
            cache.clearAndFree();
        }
    }

    // Also clear column metadata cache since column types/names may have changed
    {
        column_cache_mutex.lockDetaching();
        defer column_cache_mutex.unlock();
        if (column_cache) |*cc| {
            var cit = cc.iterator();
            while (cit.next()) |entry| {
                c.Py_DecRef(entry.value_ptr.*);
            }
            cc.clearAndFree();
        }
    }
    // last_columns is threadlocal — only clear this thread's copy
    if (last_columns) |old| {
        c.Py_DecRef(old);
        last_columns = null;
    }

    return py.pyNone();
}

/// _db_stmt_cache_stats() -> dict with {hits, misses, evictions, entries, max_entries}
/// Returns current prepared statement cache statistics. All counters are cumulative.
pub fn db_stmt_cache_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const hits = prep_stmt_hits.total();
    const misses = prep_stmt_misses.total();
    const evictions = prep_stmt_evictions.total();

    // Get current entry count under lock
    prep_stmt_mutex.lock();
    const entries: u64 = if (prep_stmt_cache) |*cache_| cache_.count() else 0;
    prep_stmt_mutex.unlock();

    const dict = c.PyDict_New() orelse return null;
    inline for (.{
        .{ "hits", hits },
        .{ "misses", misses },
        .{ "evictions", evictions },
        .{ "entries", entries },
        .{ "max_entries", @as(u64, PREP_STMT_CACHE_MAX) },
    }) |item| {
        const val = c.PyLong_FromUnsignedLongLong(item[1]) orelse {
            c.Py_DecRef(dict);
            return null;
        };
        if (!py.dictSetCStr(dict, item[0], val)) {
            c.Py_DecRef(val);
            c.Py_DecRef(dict);
            return null;
        }
        c.Py_DecRef(val);
    }
    return dict;
}

/// _db_reset_stmt_cache_stats() -> None — reset hit/miss/eviction counters to zero.
pub fn db_reset_stmt_cache_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    prep_stmt_hits.reset();
    prep_stmt_misses.reset();
    prep_stmt_evictions.reset();
    return py.pyNone();
}

/// The longest prepared-statement name `getPreparedName` mints: `hd_` and the
/// twenty digits of a u64 counter.
const PREP_NAME_MAX: usize = 3 + 20;
// bounded: PREP_NAME_MAX — the widest name the counter can spell; a cached name
// longer than this is refused by copyPrepName rather than cut short.
const PrepNameBuf = [PREP_NAME_MAX]u8;

/// Copy a cached name out into the caller's buffer, or "" (no cache name, run
/// unprepared) for one that does not fit — never a shortened name, which could
/// be another statement's.
fn copyPrepName(name: []const u8, out: *PrepNameBuf) []const u8 {
    if (name.len > out.len) return "";
    @memcpy(out[0..name.len], name);
    return out[0..name.len];
}

/// The prepared-statement name for `sql`, COPIED into `out`.
///
/// The name lives in a cache every thread shares, and that cache is emptied
/// when it fills and by `_db_clear_stmt_cache` — both from any thread, at any
/// moment. A caller that held a slice into it across its query was reading
/// freed memory when that happened, and sending whatever the allocator had put
/// there as the statement name in Bind: another statement's name, when the
/// block had been handed out again for one, which executes THAT statement.
/// The copy is taken under the cache's own lock, so it is the name the SQL was
/// cached under whatever happens to the cache afterwards.
fn getPreparedName(sql: []const u8, out: *PrepNameBuf) []const u8 {
    const hash = hashSql(sql);

    // Lock protects both cache lookup and insert — prevents concurrent
    // HashMap access that causes SafetyLock panic under free-threading.
    prep_stmt_mutex.lock();
    defer prep_stmt_mutex.unlock();

    const cache = getPrepStmtCache();
    if (cache.get(hash)) |name| {
        prep_stmt_hits.add(1);
        return copyPrepName(name, out);
    }
    prep_stmt_misses.add(1);

    // Evict ~25% of entries when cache is full to prevent unbounded growth.
    // Uses clearAndFree which is O(1) — simpler and faster than selective eviction.
    // The prep_stmt_counter is NOT reset (monotonic), so new names don't collide
    // with prepared statements still cached on PostgreSQL connections.
    if (cache.count() >= PREP_STMT_CACHE_MAX) {
        trace("getPreparedName: cache full ({d} entries), evicting all", .{cache.count()});
        const evicted_count = cache.count();
        var it = cache.iterator();
        while (it.next()) |entry| {
            allocator.free(entry.value_ptr.*);
        }
        cache.clearAndFree();
        prep_stmt_evictions.add(evicted_count);
    }

    // Generate new name "hd_0", "hd_1", etc.
    // Atomic fetch_add ensures unique names even if lock is released between calls.
    const counter = prep_stmt_counter.fetchAdd(1, .monotonic);
    const name = allocator.print("hd_{d}", .{counter}) catch return "";
    cache.put(hash, name) catch {
        allocator.free(name);
        return "";
    };
    return copyPrepName(name, out);
}

/// _db_warmup_statements(pool_handle, sql_list) — pre-parse SQL statements to prime the cache.
/// First execution of each SQL does Parse+Describe round-trip with PostgreSQL.
/// Subsequent queries using these SQL strings skip Parse entirely (33% faster).
pub fn db_warmup_statements(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var sql_list: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lO!", &pool_handle, &c.PyList_Type, &sql_list) == 0) return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("warmup_statements: no connection available");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    const list = sql_list.?;
    const n: usize = @intCast(c.PyList_Size(list));
    var warmed: i64 = 0;

    for (0..n) |i| {
        // A strong reference: the SQL text is used across a server round
        // trip, and the list is the caller's. A list that shrank ends the
        // warmup — there is nothing left to prime.
        const item = py.listGetRef(list, @as(c.Py_ssize_t, @intCast(i))) catch {
            c.PyErr_Clear();
            break;
        };
        defer c.Py_DecRef(item);
        if (c.PyUnicode_Check(item) == 0) continue;
        var slen: c.Py_ssize_t = 0;
        const sptr = c.PyUnicode_AsUTF8AndSize(item, &slen) orelse continue;
        const sql = sptr[0..@intCast(slen)];

        // Generate a cache name for this SQL — registers in our name map
        var prep_buf: PrepNameBuf = undefined;
        const cache_name = getPreparedName(sql, &prep_buf);
        if (cache_name.len == 0) continue;

        // Execute a lightweight query to trigger Parse+Describe caching on the connection.
        // Use queryOpts with cache_name to prime pg.zig's internal prepared statement cache.
        var result = conn.queryOpts(sql, .{}, .{ .cache_name = cache_name }) catch continue;
        // Drain the result (we don't care about the data, just the Parse+Describe).
        // On a mid-stream error, recover the connection so it isn't left wedged
        // in .query for the next warmup/query (F10).
        while (true) {
            _ = result.next() catch {
                recoverAfterRowError(result, conn);
                break;
            } orelse break;
        }
        result.deinit();
        warmed += 1;
    }

    trace("db_warmup_statements: warmed {d}/{d} statements", .{ warmed, n });
    return py.newInt(warmed);
}

fn getDbCacheMap() *std.StringHashMap(CacheEntry) {
    if (db_cache) |*dc| return dc;
    db_cache = std.StringHashMap(CacheEntry).init(allocator);
    return &db_cache.?;
}

// A2#5: db_routes_map is a lazily-initialized optional-of-struct — it cannot be
// atomically loaded, so a check-then-act (`if (map) |m|` then assign) racing with
// itself would double-init (leaking one map + tearing the optional) under GIL-off.
// getDbCacheMap above is safe only because every caller already holds
// db_cache_mutex; getDbRoutes has no such umbrella, so guard the init here. The
// lock is startup-only (route registration + one-time buildDispatchMap freeze),
// so it never touches the per-request serving path (that uses the frozen
// dispatch_map, not getDbRoutes). Unconditional lock, not DCL: the fast-path
// check would itself be a data race on the non-atomic optional. Once created the
// map is never reset to null, so the returned pointer stays stable after unlock.
var db_routes_mutex: py.Mutex = .{};
pub fn getDbRoutes() *std.StringHashMap(*DbRouteEntry) {
    db_routes_mutex.lock();
    defer db_routes_mutex.unlock();
    if (db_routes_map) |*m| return m;
    db_routes_map = std.StringHashMap(*DbRouteEntry).init(allocator);
    return &db_routes_map.?;
}

fn now() i64 {
    return py.timestamp();
}

/// The response-cache key for one custom-query request, or "" when this
/// request cannot be keyed and must therefore be answered from the database.
///
/// The key is the request's whole identity and every part of it is exact. The
/// pool handle leads, because the same SQL against two databases is two
/// different answers. The WHOLE statement follows, because two routes that
/// agree on a prefix are still two routes. Then every parameter value IN FULL,
/// because the parameters are what make one request to this route different
/// from another — and two values that agree on their first thirty-two bytes
/// are not the same value. A session token, an API key, a tenant id and a
/// public id all look alike that far in, and a key that kept only that much
/// would hand one caller's rows to another.
///
/// Values arrive from the path and the query string, so none of them has a
/// length this process chooses. A key that does not fit the caller's buffer is
/// refused rather than shortened: the request costs one database query, where a
/// shortened key costs the wrong answer, silently, for as long as it is cached.
fn buildCustomQueryCacheKey(
    kb: *py.bounds.Builder,
    pool_handle: i64,
    custom_sql: []const u8,
    param_values: []const ?[]const u8,
) []const u8 {
    kb.print("Q:{d}:{d}:", .{ pool_handle, custom_sql.len }) catch return "";
    kb.append(custom_sql) catch return "";
    for (param_values) |v_opt| {
        // Each part carries its own length. Joining the parts with a separator
        // alone is ambiguous when a value contains the separator: the values
        // ["a:b", "c"] and ["a", "b:c"] both render as ":a:b:c", which is two
        // different requests with one key. The length says where each value
        // ends, so no arrangement of bytes a caller sends can imitate another.
        // An absent parameter is its own marker, distinct from one that is
        // present and empty.
        if (v_opt) |v| {
            kb.print(":{d}:", .{v.len}) catch return "";
            kb.append(v) catch return "";
        } else {
            kb.append(":-") catch return "";
        }
    }
    return kb.written();
}

/// Thread-safe cache lookup. Returns an OWNED copy of the cached body (the
/// caller must free it) or null on miss/expired. The copy is made while the
/// lock is held: returning the interior `entry.body` slice and using it after
/// the lock drops is a use-after-free, because another thread can evict/
/// invalidate + free that entry before the caller finishes sending it (F12).
fn cacheGet(key: []const u8) ?[]u8 {
    if (!db_cache_enabled) return null;
    db_cache_mutex.lock();
    defer db_cache_mutex.unlock();

    const cache = getDbCacheMap();
    if (cache.get(key)) |entry| {
        // TTL check
        if (db_cache_ttl > 0 and (now() - entry.created_at) > db_cache_ttl) {
            // Expired — remove it, freeing key, body AND table (the table dupe
            // was leaked on this path before) and correcting the byte accounting.
            if (cache.fetchRemove(key)) |removed| {
                db_cache_total_bytes -|= removed.value.body.len;
                allocator.free(@constCast(removed.key));
                allocator.free(@constCast(removed.value.body));
                allocator.free(@constCast(removed.value.table));
                db_cache_count -|= 1;
            }
            return null;
        }
        // bounded: a cached body this process has no memory to copy is answered as a cache
        // MISS, and the request is served from the database - never from a partial copy.
        return allocator.dupe(u8, entry.body) catch null;
    }
    return null;
}

/// Thread-safe cache put. Evicts oldest entries if full.
fn cachePut(key: []const u8, body: []const u8, table: []const u8) void {
    if (!db_cache_enabled) return;
    db_cache_mutex.lock();
    defer db_cache_mutex.unlock();

    // Reject entries that are individually too large (>16MB single entry)
    if (body.len > 16 * 1024 * 1024) return;

    // LRU eviction: if full by count or total bytes, remove ~10% oldest entries
    if (db_cache_count >= DB_CACHE_MAX or db_cache_total_bytes >= DB_CACHE_MAX_BYTES) {
        evictOldest(DB_CACHE_MAX / 10);
    }

    const key_dupe = allocator.dupe(u8, key) catch return;
    const body_dupe = allocator.dupe(u8, body) catch {
        allocator.free(key_dupe);
        return;
    };
    const table_dupe = allocator.dupe(u8, table) catch {
        allocator.free(key_dupe);
        allocator.free(body_dupe);
        return;
    };

    const cache = getDbCacheMap();
    // If key already exists, free old value and subtract its size
    if (cache.fetchRemove(key_dupe)) |old| {
        db_cache_total_bytes -|= old.value.body.len;
        allocator.free(@constCast(old.key));
        allocator.free(@constCast(old.value.body));
        allocator.free(@constCast(old.value.table));
        db_cache_count -|= 1;
    }

    cache.put(key_dupe, .{
        .body = body_dupe,
        .table = table_dupe,
        .created_at = now(),
    }) catch {
        allocator.free(key_dupe);
        allocator.free(body_dupe);
        allocator.free(table_dupe);
        return;
    };
    db_cache_count += 1;
    db_cache_total_bytes += body_dupe.len;
}

/// Per-table invalidation — clears ALL entries belonging to the specified table.
/// Batches in groups of 256 to avoid unbounded stack allocation while handling
/// tables with any number of cached entries.
fn invalidateTableCache(table: []const u8) void {
    db_cache_mutex.lock();
    defer db_cache_mutex.unlock();

    const cache = getDbCacheMap();

    // Repeat until all matching entries are removed
    while (true) {
        var keys_to_remove: [256][]const u8 = undefined;
        var remove_count: usize = 0;

        var it = cache.iterator();
        while (it.next()) |entry| {
            if (std.mem.eql(u8, entry.value_ptr.table, table) or table.len == 0) {
                keys_to_remove[remove_count] = entry.key_ptr.*;
                remove_count += 1;
                if (remove_count >= 256) break; // batch full
            }
        }

        if (remove_count == 0) break; // done — no more matches

        for (keys_to_remove[0..remove_count]) |key| {
            if (cache.fetchRemove(key)) |removed| {
                db_cache_total_bytes -|= removed.value.body.len;
                allocator.free(@constCast(removed.key));
                allocator.free(@constCast(removed.value.body));
                allocator.free(@constCast(removed.value.table));
                db_cache_count -|= 1;
            }
        }
    }
}

/// Evict N oldest entries (approximate LRU)
fn evictOldest(count: usize) void {
    // Already holding mutex from caller
    const cache = getDbCacheMap();
    var oldest_keys: [256][]const u8 = undefined;
    // bounded: the eviction scan samples at most 256 entries per pass, and the loop below stops
    // at that count.
    var oldest_times: [256]i64 = undefined;
    var oldest_count: usize = 0;
    const max_evict = @min(count, 256);

    var it = cache.iterator();
    while (it.next()) |entry| {
        const age = entry.value_ptr.created_at;
        if (oldest_count < max_evict) {
            oldest_keys[oldest_count] = entry.key_ptr.*;
            oldest_times[oldest_count] = age;
            oldest_count += 1;
        } else {
            // Replace the newest in our evict list if this one is older
            var newest_idx: usize = 0;
            for (0..oldest_count) |j| {
                if (oldest_times[j] > oldest_times[newest_idx]) newest_idx = j;
            }
            if (age < oldest_times[newest_idx]) {
                oldest_keys[newest_idx] = entry.key_ptr.*;
                oldest_times[newest_idx] = age;
            }
        }
    }

    for (oldest_keys[0..oldest_count]) |key| {
        if (cache.fetchRemove(key)) |removed| {
            db_cache_total_bytes -|= removed.value.body.len;
            allocator.free(@constCast(removed.key));
            allocator.free(@constCast(removed.value.body));
            allocator.free(@constCast(removed.value.table));
            db_cache_count -|= 1;
        }
    }
}

/// Set Python error with full PostgreSQL error details from connection
/// Recover a connection after Result.next() fails mid-stream (F10). A bare
/// `next() catch null` is indistinguishable from clean end-of-rows, so callers
/// used to return a SILENTLY TRUNCATED row set as success — and worse, left
/// _state=.query with a trailing ReadyForQuery undrained, wedging pinned/
/// thread-owned connections (every later query → ConnectionBusy). Drain the
/// remaining protocol traffic back to ReadyForQuery so the connection is
/// reusable; if the wire is too broken to drain, mark it failed so the pool
/// discards it on release instead of handing back a desynced connection.
/// Callers must SURFACE the error (setPgError + return) rather than continue.
fn recoverAfterRowError(result: *pg.Result, conn: *pg.Conn) void {
    result.drain() catch {
        conn._state = .fail;
    };
}

/// Finish with a Result whose caller may stop reading before the rows run out.
///
/// pg.zig returns a connection to `.idle` only when the result's trailing
/// CommandComplete and ReadyForQuery have been read, which `Result.next()`
/// does on the call that answers null and `Result.deinit()` deliberately does
/// not (it cannot report a failure). A caller that reads the one row it is
/// going to send, or stops when its output buffer is full, therefore returns
/// with those two messages still on the wire and the connection stuck in
/// `.query`. That connection is thread-owned for the life of the worker
/// thread, so nothing returns it to the pool and resets it, and every later
/// query on that thread fails `canQuery()` with ConnectionBusy and no
/// PostgreSQL error to name. Draining is that missing read, made
/// unconditional; a wire too broken to drain marks the connection failed so
/// the pool discards it rather than handing on a desynced one. Defer this
/// INSTEAD OF `result.deinit()` wherever the row loop has an early exit.
fn finishResult(result: *pg.Result, conn: *pg.Conn) void {
    recoverAfterRowError(result, conn);
    result.deinit();
}

/// The SQLSTATEs this side of the wire raises for failures the server never
/// answered — the SQL standard's client codes, so the Python driver classifies
/// them by the same table as a server's.
///
/// 08001: the connection could not be established and no server refused it
/// (a refusal raises `ConnectRefused` with the server's own code). 08003: there is no
/// connection to run on (none configured, the pool gave none, a pinned handle
/// names nothing). 08006: the connection failed mid-statement (socket error,
/// timeout, protocol desync). 22000: a parameter could not be encoded for the
/// type the server described — a data exception. 53200: out of memory. 53300:
/// the pool cannot hand this thread a connection (every one is thread-owned).
pub const SQLSTATE_CONNECT_FAILED = "08001";
pub const SQLSTATE_NO_CONNECTION = "08003";
pub const SQLSTATE_CONNECTION_FAILURE = "08006";
pub const SQLSTATE_BIND_REFUSED = "22000";
pub const SQLSTATE_OUT_OF_MEMORY = "53200";
pub const SQLSTATE_QUERY_CANCELED = "57014";
pub const SQLSTATE_POOL_EXHAUSTED = "53300";
/// 08H01 (an implementation-defined subclass of class 08, connection
/// exception): the connection a transaction block was open on failed or was
/// ended by the server, so the block is gone (the server rolled it back with
/// its session), and this statement was refused without being sent. The
/// Python driver raises it as `TransactionConnectionLost`.
pub const SQLSTATE_TRANSACTION_CONNECTION_LOST = "08H01";

/// Whether the transaction block that was open on `conn` went with it: a
/// block was open when the server last said where the session stood
/// (`_in_block`), and the connection has since failed (a wire error, a
/// desync) or the server has ended the session while it sat between
/// statements (`Stream.idleHasSpoken`, one zero-timeout poll; such a
/// connection is marked failed and `_server_closed` so its release replaces
/// it as one the server closed).
///
/// A connection that answers this is never replaced under the block: a fresh
/// connection would run the block's next statement outside it, autocommitted,
/// and its COMMIT -- "no transaction in progress", a warning -- would report
/// success for a transaction whose earlier statements the server had already
/// rolled back. Every statement on it is refused instead, until a ROLLBACK
/// ends the block (`endLostBlock`).
fn blockLostOn(conn: *pg.Conn) bool {
    if (!conn._in_block) return false;
    if (conn._state == .fail) return true;
    if (conn._state != .transaction and conn._state != .transaction_failed) return false;
    if (!conn._stream.idleHasSpoken()) return false;
    conn._server_closed = true;
    conn._state = .fail;
    return true;
}

/// Raise `TransactionConnectionLost` (08H01) for a statement refused on a
/// connection whose block is gone (`blockLostOn`). Raised only on a thread
/// that holds a Python thread state.
fn setTransactionConnectionLost() void {
    if (py.PyThreadState_GetUnchecked() == null) return;
    py.setDbError(
        SQLSTATE_TRANSACTION_CONNECTION_LOST,
        "",
        "TransactionConnectionLost: the connection this transaction was open on failed or was ended by the server; the server rolled the transaction back, this statement was not sent, and none will be until a ROLLBACK ends the transaction",
        .{},
    );
}

/// Whether `sql` is a statement that ends a transaction block by rolling it
/// back -- ROLLBACK or ABORT, optionally with WORK or TRANSACTION, any case,
/// trailing semicolons -- and nothing else (not ROLLBACK TO SAVEPOINT, not
/// ROLLBACK PREPARED, not a ROLLBACK followed by another statement).
fn isRollbackStatement(sql: []const u8) bool {
    var words = std.mem.tokenizeAny(u8, sql, " \t\r\n;");
    const first = words.next() orelse return false;
    if (!std.ascii.eqlIgnoreCase(first, "rollback") and !std.ascii.eqlIgnoreCase(first, "abort")) return false;
    const second = words.next() orelse return true;
    if (!std.ascii.eqlIgnoreCase(second, "work") and !std.ascii.eqlIgnoreCase(second, "transaction")) return false;
    return words.next() == null;
}

test "isRollbackStatement names only a whole-block rollback" {
    for ([_][]const u8{ "ROLLBACK", "rollback", "  Rollback ; ", "ROLLBACK WORK", "rollback transaction;", "ABORT", "abort work" }) |sql| {
        try std.testing.expect(isRollbackStatement(sql));
    }
    for ([_][]const u8{ "", ";", "ROLLBACK TO SAVEPOINT sp_2", "ROLLBACK PREPARED 'x'", "ROLLBACK; SELECT 1", "ROLLBACK WORK NOW", "COMMIT", "SELECT 'ROLLBACK'", "ROLLBACKS" }) |sql| {
        try std.testing.expect(!isRollbackStatement(sql));
    }
}

/// A ROLLBACK on a handle whose block is lost (`blockLostOn`) ends the block,
/// and that is all it does: the server already rolled the block back with its
/// session, so nothing is sent. A thread-owned connection is given back (the
/// pool replaces it) and the thread's next statement takes a fresh one; a
/// pinned connection stays its holder's, failed, until released. True when
/// it ended a lost block -- the caller answers the ROLLBACK as done.
fn endLostBlock(handle: i64) bool {
    if (handle < -1) {
        const ref = pinnedRefOf(handle) orelse return false;
        const conn = pinnedLive(ref) orelse return false;
        if (!blockLostOn(conn)) return false;
        conn._in_block = false;
        return true;
    }
    if (per_op_thread) return false;
    switch (tryThreadOwned(handle)) {
        .lost => |slot| {
            giveBackClaimedSlot(slot);
            return true;
        },
        .slot => |slot| {
            slot.busy.store(false, .release);
            return false;
        },
        .none => return false,
    }
}

/// The client SQLSTATE for a statement that failed on this side of the wire
/// with no server error: a bind the encoder refused is a data exception,
/// running out of memory is insufficient resources, anything else — a socket
/// error, a timeout, a busy or desynced connection, a malformed reply — is the
/// connection failing.
fn clientSqlstate(failure: *const pg.types.BindFailure) []const u8 {
    // A statement whose next round a sent cancel refused (`pg.cancel.beforeNextRound`):
    // the server's own query_canceled, as a cancel that took effect would end it.
    if (std.mem.eql(u8, failure.err_name, "QueryCanceled")) return SQLSTATE_QUERY_CANCELED;
    if (failure.param_index != null or failure.explanation().len > 0) return SQLSTATE_BIND_REFUSED;
    if (std.mem.eql(u8, failure.err_name, "OutOfMemory")) return SQLSTATE_OUT_OF_MEMORY;
    return SQLSTATE_CONNECTION_FAILURE;
}

/// Raise the error a failed statement ends in, naming what failed.
///
/// A server error names itself (`conn.err`) and carries its SQLSTATE and the
/// constraint it names, which is what the Python driver classifies by. A
/// failure on this side of the wire — a parameter the encoder refused for the
/// type the server described, a connection that was busy — has no server
/// message, and used to surface as the bare prefix, "Query failed [SQL: …]",
/// which says neither which value nor why. The bind layer records the
/// parameter's position, the error and, where it has one, a sentence; the
/// message carries all of it, and the error carries the client SQLSTATE
/// `clientSqlstate` names.
fn setPgError(conn: *pg.Conn, prefix: []const u8, sql: []const u8) void {
    defer pg.types.clearBindFailure();
    const shown = sql[0..@min(sql.len, 200)];
    if (conn.err) |err| {
        const said = if (err.message.len > 0) err.message else "unknown error";
        py.setDbErrorWithMessage(err.code, err.constraint orelse "", said, "{s}: {s} [SQL: {s}]", .{
            prefix,
            said,
            shown,
        });
        return;
    }
    const failure = &pg.types.bind_failure;
    const code = clientSqlstate(failure);
    const why = failure.explanation();
    if (failure.param_index) |index| {
        if (why.len > 0) {
            py.setDbError(code, "", "{s}: parameter ${d}: {s} [SQL: {s}]", .{ prefix, index + 1, why, shown });
        } else {
            py.setDbError(code, "", "{s}: parameter ${d} could not be encoded for the type the server described ({s}) [SQL: {s}]", .{
                prefix, index + 1, failure.err_name, shown,
            });
        }
    } else if (why.len > 0) {
        py.setDbError(code, "", "{s}: {s} [SQL: {s}]", .{ prefix, why, shown });
    } else if (failure.err_name.len > 0) {
        py.setDbError(code, "", "{s}: {s} [SQL: {s}]", .{ prefix, failure.err_name, shown });
    } else {
        py.setDbError(code, "", "{s} [SQL: {s}]", .{ prefix, shown });
    }
}

/// A statement's Zig error, kept for `setPgError`; for the sites whose result
/// is an optional rather than the error itself.
fn noteExecError(err: anyerror) ?*pg.Result {
    pg.types.noteFailure(err);
    return null;
}

/// Acquire a Postgres connection.
/// If a pinned connection is active (transaction mode), uses that.
/// Otherwise: per-thread conn → pool.
/// Acquire a connection by handle.
///
/// Handle encoding — two disjoint spaces, so a value names exactly one thing:
///   >= 0: pool registry index — acquires from that pool
///   -1:   names nothing (the "no pool" value)
///   < -1: pinned connection — handle = -((generation << 10 | pinned_slot) + 2),
///         returns the pinned conn only while that slot is live at that
///         generation; e.g. -2 = slot 0 generation 0, -3 = slot 1 generation
///         0, -1026 = slot 0 generation 1
/// A pinned slot's raw index never leaves this file: _db_conn_acquire returns
/// the encoded handle and every pinned entry point decodes it (pinnedRefOf),
/// so a slot number can never be passed where a pool index is read, and a
/// handle from before a slot was reused never names the slot's new occupant.
///
/// This is the correct architecture: each call specifies which pool/connection
/// to use. No global mutable state needed for Django's connection management.
/// A pool connection together with the lease it was checked out under
/// (`Conn.lease()` read right after the acquire). Every holder that gives a
/// connection back keeps the two together, so its release names the checkout
/// it ends and the pool can refuse one that ends somebody else's.
const Held = struct {
    conn: *pg.Conn,
    lease: u64,
};

/// Give a held connection back to its pool. The holders here are structural
/// (one AcquireResult per op, a thread slot won by CAS, a pinned slot won by
/// its generation CAS), so the pool's refusal of a stale lease is not expected;
/// if it ever comes, the pool has counted it (`stale_release_count`) and the
/// connection belongs to its current holder, so nothing more is done here.
fn giveBack(held: Held) void {
    held.conn.release(held.lease) catch |err| {
        trace("giveBack: conn={x} lease={d} refused: {}", .{ @intFromPtr(held.conn), held.lease, err });
    };
}

const AcquireResult = struct {
    conn: *pg.Conn,
    // The pool lease of a pool-path checkout (`should_release`); unused
    // otherwise (a pinned or thread-owned connection is given back by its slot).
    lease: u64 = 0,
    should_release: bool, // false for pinned connections
    // Set when the connection is thread-owned: the slot is BUSY for the
    // duration of the operation and must be idled again via releaseAcquired.
    slot: ?*ThreadOwnedSlot = null,
};

/// End an acquireConn/acquireConnByHandle operation. EVERY caller must defer
/// this: it either returns a pool-path connection, or marks a thread-owned
/// slot idle again so db_close_pool's reaper can safely reclaim it (a busy
/// slot is mid-op and is left for the owner's lazy cleanup instead). Pinned
/// connections pass through untouched — their release is the explicit
/// _db_conn_release call.
fn releaseAcquired(acq: AcquireResult) void {
    // A cancel being sent for this operation's statement is resolved before
    // the connection goes anywhere (`pg.cancel.statementEnds`).
    pg.cancel.statementEnds();
    if (acq.should_release) {
        giveBack(.{ .conn = acq.conn, .lease = acq.lease });
    } else if (acq.slot) |slot| {
        slot.busy.store(false, .release);
    }
}

/// The 57014 a cancellable operation's statement is refused with when the
/// operation was cancelled before it started: it is never sent.
fn setCanceledBeforeStart() void {
    if (py.PyThreadState_GetUnchecked() == null) return;
    py.setDbError(
        SQLSTATE_QUERY_CANCELED,
        "",
        "QueryCanceled: the operation was cancelled before this statement started, and it was not sent",
        .{},
    );
}

/// A connection for one operation's statement (`acquireConnByHandleFor`),
/// recorded for cancellation when the calling thread runs a cancellable
/// operation (`pg.cancel`): refused, given back untouched, when that
/// operation was cancelled before this statement started.
fn acquireConnByHandle(handle: i64) ?AcquireResult {
    const acq = acquireConnByHandleFor(handle) orelse return null;
    pg.cancel.statementBegins(acq.conn) catch {
        releaseAcquired(acq);
        setCanceledBeforeStart();
        return null;
    };
    return acq;
}

/// A pinned connection for one operation's statement, recorded for
/// cancellation as `acquireConnByHandle` records one. The caller ends it with
/// `pg.cancel.statementEnds()`.
fn pinnedConnForStatement(handle: i64) ?*pg.Conn {
    const conn = pinnedConnOrRefuse(handle) orelse return null;
    if (blockLostOn(conn)) {
        setTransactionConnectionLost();
        return null;
    }
    pg.cancel.statementBegins(conn) catch {
        setCanceledBeforeStart();
        return null;
    };
    return conn;
}

fn acquireConnByHandleFor(handle: i64) ?AcquireResult {
    if (handle < -1) {
        // Pinned connection: handle = -((gen << 10 | slot) + 2). Per-query hot
        // path — two atomic loads off one slot of a non-reallocating array
        // (see pinned_slots).
        const ref = pinnedRefOf(handle) orelse {
            trace("acquireConnByHandle: pinned handle={d} is out of range", .{handle});
            return null;
        };
        if (pinnedLive(ref)) |conn| {
            trace("acquireConnByHandle: pinned slot={d} gen={d} conn={x}", .{ ref.slot, ref.gen, @intFromPtr(conn) });
            if (blockLostOn(conn)) {
                setTransactionConnectionLost();
                return null;
            }
            return .{ .conn = conn, .should_release = false };
        }
        trace("acquireConnByHandle: pinned slot={d} gen={d} is not live", .{ ref.slot, ref.gen });
        return null;
    }

    // ── FAST PATH: Thread-owned connection (NO MUTEX) ──
    // Check if this thread already owns a connection for this pool.
    // This is the zero-contention path for repeat queries under free-threading.
    // Skipped entirely for per-op threads (see `per_op_thread`): they
    // must acquire/release per op, never pin a connection.
    if (!per_op_thread) {
        switch (tryThreadOwned(handle)) {
            .slot => |slot| {
                const conn = slot.conn.?;
                trace("acquireConnByHandle: thread-owned conn={x}", .{@intFromPtr(conn)});
                return .{ .conn = conn, .should_release = false, .slot = slot };
            },
            .lost => |slot| {
                // The block this thread opened on its connection is gone with
                // it: refused, never run on a fresh connection outside it.
                slot.busy.store(false, .release);
                setTransactionConnectionLost();
                return null;
            },
            .none => {},
        }
    }

    // ── SLOW PATH: Acquire from pool (MUTEX) ──
    // This thread's first touch of a pool (or every touch, once the slots are
    // all taken). A slot this thread still holds for a pool that has since
    // closed — it was mid-query when the close ran, so the close's reaper left
    // it — is given back here: nothing else will ever name its handle again
    // (the registry has moved past that generation), and until it is given
    // back it keeps a slot and the closed pool's server connection.
    if (!per_op_thread) reclaimOwnClosingSlots(std.Thread.getCurrentId());
    const pool = retainPoolByHandle(handle) orelse {
        trace("acquireConnByHandle: NO POOL for handle={d}", .{handle});
        setNoPoolError(handle);
        return null;
    };
    // Transient resolution reference: keeps the pool alive across the checks
    // and the (possibly waiting) pool.acquire below. A successful checkout
    // holds its own reference, so dropping this at every exit is correct.
    defer pool.unref();

    // Undersized-pool fast-fail. A connection owned by another thread's slot
    // never comes back while that thread lives, so once every connection of
    // the pool is thread-owned — and this thread is not an owner, which the
    // fast path above established — a wait in the pool has nothing to end it
    // but its deadline. `poolHopeless` is asked by the pool every time it is
    // about to wait, not once before: the connections a waiter was waiting
    // for may become thread-owned WHILE it waits (the threads that took them
    // were still connecting, or holding them for a transaction, and claimed
    // their slots after), and the thread that claims the last one wakes the
    // waiters (`pool.wakeWaiters` below) so each asks again and leaves with
    // the diagnosis instead of sleeping out the acquire timeout.
    const conn = pool.acquireUnless(handle, poolHopeless) catch |err| {
        trace("acquireConnByHandle: acquire FAILED for handle={d}: {} pool_avail={d} pool_missing={d} pool_size={d}", .{
            handle,
            err,
            pool._available,
            pool._missing,
            pool._conns.len,
        });
        setPoolAcquireError(err, pool, handle);
        return null;
    };

    // Try to claim a thread-owned slot for next time (avoid mutex on repeat
    // queries). Per-op threads never claim: they release per op so the
    // connection returns to the pool (with session reset) after every query.
    const lease = conn.lease();
    if (!per_op_thread) {
        if (claimThreadSlot(handle, .{ .conn = conn, .lease = lease })) |slot| {
            trace("acquireConnByHandle: claimed thread slot for handle={d} conn={x}", .{ handle, @intFromPtr(conn) });
            // This connection is out of circulation for the thread's life. If
            // it was the pool's last, a thread already waiting in the pool
            // now waits for nothing: wake it to ask `poolHopeless` again.
            // Once per thread per pool, never per query.
            if (poolHopeless(handle, pool._conns.len)) pool.wakeWaiters();
            return .{ .conn = conn, .should_release = false, .slot = slot }; // Owned by thread now
        }
    }

    // All slots taken — use regular pool acquire/release path
    trace("acquireConnByHandle: pool handle={d} conn={x}", .{ handle, @intFromPtr(conn) });
    return .{ .conn = conn, .lease = lease, .should_release = true };
}

/// The generic "no connection" message a caller raises when
/// `acquireConnByHandle` hands it null — but only when the acquire did not
/// already say something better.
///
/// One of the null returns above is a DIAGNOSIS: the undersized-pool arm names
/// the pool size, the number of threads holding every slot, and the setting to
/// raise. A caller that then called `py.setError` unconditionally replaced that
/// sentence with "Database connection unavailable" before Python ever saw it,
/// so the one configuration mistake the native layer can identify by itself
/// reached the operator as the message that says nothing. Setting the generic
/// message only when the error indicator is clear keeps both: a caller with a
/// diagnosis raises the diagnosis, a caller without one raises its own message.
fn setNoConnError(comptime msg: []const u8) void {
    if (c.PyErr_Occurred() != null) return;
    py.setDbError(SQLSTATE_NO_CONNECTION, "", msg, .{});
}

/// Raise, by name, why `pool.acquireUnless()` handed back no connection.
///
/// `PoolUndersized`: every connection of pool `handle` is owned by a thread
/// slot, so no wait could end — 53300, naming the size and the setting to
/// raise. `PoolClosed`: the pool was closed while this thread waited in it, or before
/// its acquire began — SQLSTATE 08003 (connection_does_not_exist), the SQL
/// standard's code for "there is no connection to run on", which is exactly
/// what a closed pool leaves; the Python driver files it as an
/// OperationalError. `PoolAcquireTimeout`: every connection stayed checked out
/// for the whole acquire budget — 53300, the resources class the undersized
/// pool already answers with. Anything else is the connect a growing pool made
/// for this caller failing — `ConnectRefused` with the server's SQLSTATE when
/// the server refused it, else 08001.
///
/// Raised only on a thread that holds a Python thread state. A native route's
/// worker answers its own 503 and has no Python error indicator to write to.
fn setPoolAcquireError(err: anyerror, pool: *pg.Pool, handle: i64) void {
    if (py.PyThreadState_GetUnchecked() == null) return;
    switch (err) {
        error.PoolUndersized => py.setDbError(
            SQLSTATE_POOL_EXHAUSTED,
            "",
            "Pool undersized: all {d} connections are permanently owned by threads that pin one for life (pool_size={d}, {d} threads are holding all slots). Only native request workers, the main thread and threads not started through hyperdjango.threadstart pin a connection; the pool is sized for the request workers plus headroom. Start background threads with threadstart.platform_thread (they then acquire per op), or raise HYPER_POOL_SIZE above the number of pinning threads.",
            .{ pool._conns.len, pool._conns.len, countThreadOwnedForPool(handle) },
        ),
        error.PoolClosed => py.setDbError(
            SQLSTATE_NO_CONNECTION,
            "",
            "PoolClosed: the connection pool was closed while this thread was acquiring a connection from it",
            .{},
        ),
        error.Timeout => py.setDbError(
            SQLSTATE_POOL_EXHAUSTED,
            "",
            "PoolAcquireTimeout: no connection came free within the pool's acquire timeout ({d} ms, pool_size={d}); raise DB_POOL_ACQUIRE_TIMEOUT_MS or the pool size",
            .{ pool._opts.timeout, pool._conns.len },
        ),
        else => {
            // The server's words when it refused the new connection (its
            // database dropped, the role's password changed since the pool
            // opened), taken on every failure so none outlives its error.
            const refusal = pg.pool.takeServerRefusal();
            defer if (refusal) |r| r.deinit();
            if (refusal) |r| {
                if (err == error.PG) {
                    // The server echoes what it was sent: withhold the
                    // credential the pool authenticates with wherever it shows.
                    const password = pool._opts.auth.password;
                    const sent: SentNames = .{ .user = pool._opts.auth.username, .database = pool._opts.auth.database };
                    const said = redactEchoedSecrets(allocator, r.message, "", password, sent);
                    defer said.deinit(allocator);
                    const detail = redactEchoedSecrets(allocator, r.detail, "", password, sent);
                    defer detail.deinit(allocator);
                    // The server's SQLSTATE is the error's code; the class
                    // (ConnectRefused) says the connect failed.
                    py.setConnectRefused(
                        r.code,
                        "Failed to open a pool connection for this acquire: the server refused it: {s} (SQLSTATE {s}){s}{s}",
                        .{ said.text, r.code, if (detail.text.len > 0) "; " else "", detail.text },
                    );
                    return;
                }
            }
            // bounded: the clause is written through a fixed writer that stops at the
            // buffer's end (HostOutcomes.MAX hosts, each label at most LABEL_BYTES).
            var hosts_buf: [1024]u8 = undefined;
            py.setDbError(
                SQLSTATE_CONNECT_FAILED,
                "",
                "Failed to open a pool connection for this acquire (err={s}{s})",
                .{ @errorName(err), hostOutcomesClause(&hosts_buf) },
            );
        },
    }
}

// ── Thread-owned connection slots ────────────────────────────────────────────
// Eliminates pool mutex contention for repeat queries on the same thread.
//
// Design: Fixed array of 64 slots. Each slot has an atomic owner_tid and an
// atomic `busy` flag marking an operation in progress on the slot's conn.
// Fast path (NO MUTEX): scan for owner_tid == my_tid → win `busy` → reuse.
// Slow path (first query): atomic CAS to claim empty slot → acquire from pool.
// Cleanup: _db_release_thread_conn() releases the slot back explicitly;
// db_close_pool reaps IDLE slots (busy-CAS win = provably not mid-op) and
// leaves busy ones to the owner, which sees the pool marked closing on its
// next use of that handle, or on its next slow path whatever pool it names
// (reclaimOwnClosingSlots), and releases its own connection (lazy, steal-free
// — reclaiming a mid-op conn would hand one PG socket to two threads). Slots
// record the versioned pool handle, so a leftover slot of a closed pool never
// matches the pool that reuses its registry index.
//
// This is the critical optimization for Python 3.14t free-threaded mode where
// real OS threads compete for the pool mutex on every query.

// A thread the PLATFORM starts — every `hyperdjango.threadstart.platform_thread`
// (durable and in-memory task workers, the lease renewer, schedulers, the
// meter flusher, the slow-query writer, the pool heartbeat, a service's
// background jobs) and every `ContextIsolatingExecutor` worker (the DB offload
// executor serving a MULTIPLEXING loop, a loop's default executor) — marks
// itself via `_db_mark_per_op_thread` before it runs anything. Such a thread
// must NOT retain a thread-owned connection. A native request worker has one
// logical flow for its whole life and runs a query on nearly every request, so
// pinning one connection to it is a bounded working set the pool equation
// counts (`capacity.resolve_pool_size`: one per resolved worker) and buys the
// zero-mutex fast path where it pays. A platform thread is neither: it runs
// arbitrary UNRELATED work items serially (task after task, tick after tick),
// is idle most of its life, and its number is not a thing the pool equation
// can know — a service adds jobs, an executor grows threads on demand. Pinning
// a connection to it would (a) keep that connection out of the pool while the
// thread sleeps, so the headroom the equation leaves shrinks by one for every
// background thread until the next request worker to touch the pool is refused
// as undersized, and (b) reuse one connection across unrelated work items
// WITHOUT the pool's per-release session reset, leaking SET / search_path /
// cursor / LISTEN state between them (a cross-task, potentially cross-tenant,
// session-state hazard). A per-op thread therefore acquires a pool connection
// per op and releases it right back (`should_release = true`, honored by every
// acquireConnByHandle caller's `defer`): it waits its turn in the pool's spare
// connections, bounded by the acquire timeout, and never makes the pool
// hopeless. Defaults false, so native request workers, the main thread and
// application threads keep the zero-mutex thread-owned fast path unchanged.
threadlocal var per_op_thread: bool = false;

const MAX_THREAD_SLOTS = 64;

const ThreadOwnedSlot = struct {
    owner_tid: std.atomic.Value(u64), // 0 = unowned
    // Operation-in-progress flag. Won by CAS(false→true) from exactly one of:
    // the owner starting an op (tryThreadOwned / claimThreadSlot), the owner's
    // explicit release (releaseThreadSlot), or the close reaper. Whoever holds
    // it has exclusive access to `conn` and the slot's lifecycle, which is
    // what makes the plain `conn` field safe to touch cross-thread.
    busy: std.atomic.Value(bool),
    // Only ever accessed under a won `busy` claim (see above). pool_handle is
    // additionally read cross-thread WITHOUT the claim by
    // countThreadOwnedForPool, so it must be atomic. (A2#3)
    conn: ?*pg.Conn,
    // The pool lease `conn` was checked out under; same access rule as `conn`.
    lease: u64,
    // The versioned pool handle (registry index + generation) the connection
    // was taken from. Every comparison against it is a whole-handle equality,
    // so a slot left holding a closed pool's connection never matches the
    // pool that later reuses the index: it is not counted as that pool's
    // connection, not handed out for it, and not reaped by its close.
    pool_handle: std.atomic.Value(i64),
};

// bounded: MAX_THREAD_SLOTS slots; a thread that cannot claim one falls back to the pool rather
// than growing this.
var thread_slots: [MAX_THREAD_SLOTS]ThreadOwnedSlot = init: {
    // bounded: the same MAX_THREAD_SLOTS, initialised at compile time.
    var slots: [MAX_THREAD_SLOTS]ThreadOwnedSlot = undefined;
    for (&slots) |*s| {
        s.* = .{
            .owner_tid = std.atomic.Value(u64).init(0),
            .busy = std.atomic.Value(bool).init(false),
            .conn = null,
            .lease = 0,
            .pool_handle = std.atomic.Value(i64).init(-1),
        };
    }
    break :init slots;
};

/// What `tryThreadOwned` found for the calling thread and a pool handle.
const ThreadOwned = union(enum) {
    /// No usable slot: the caller acquires from the pool.
    none,
    /// This thread's connection, its slot claimed BUSY.
    slot: *ThreadOwnedSlot,
    /// This thread's connection, its slot claimed BUSY, carried a transaction
    /// block and is gone (`blockLostOn`): kept in the slot, never replaced
    /// under the block, until a ROLLBACK ends it (`endLostBlock`).
    lost: *ThreadOwnedSlot,
};

/// Give a thread-owned slot's connection back to its pool and free the slot.
/// The caller holds the slot's BUSY claim; the claim ends here.
fn giveBackClaimedSlot(slot: *ThreadOwnedSlot) void {
    giveBack(.{ .conn = slot.conn.?, .lease = slot.lease });
    slot.conn = null;
    slot.pool_handle.store(-1, .release);
    slot.owner_tid.store(0, .release);
    slot.busy.store(false, .release);
}

/// Try to get this thread's owned connection for a pool handle (atomics only,
/// no mutex). On success the slot is returned BUSY (op in progress) — the
/// caller MUST end the op via releaseAcquired so the slot goes idle again.
/// If the slot's pool is closing, the owner releases its own connection here
/// (lazy cleanup: the close path never steals a possibly-mid-op connection)
/// and returns `.none` so the caller acquires from the current pool instead.
fn tryThreadOwned(pool_handle: i64) ThreadOwned {
    const tid = std.Thread.getCurrentId();
    for (&thread_slots) |*slot| {
        if (slot.owner_tid.load(.acquire) != tid or slot.pool_handle.load(.acquire) != pool_handle) continue;
        // Win the op window; losing means the close reaper (or a transient
        // claim probe) holds the slot right now — treat as no slot.
        if (slot.busy.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) continue;
        // Revalidate under the claim: the reaper may have recycled the slot
        // (and another thread re-claimed it) between the scan and the CAS.
        if (slot.owner_tid.load(.acquire) != tid or slot.pool_handle.load(.acquire) != pool_handle or slot.conn == null) {
            slot.busy.store(false, .release);
            continue;
        }
        const conn = slot.conn.?;
        // Safe deref even after db_close_pool: this slot's checkout holds a
        // pool reference, so the Pool memory outlives the slot's connection.
        // A connection whose wire failed (a read or write error: the peer
        // reset it, keepalive declared it dead, a result could not be drained)
        // is given back too. The pool destroys a returned connection that is
        // not idle and opens its replacement, and the caller acquires afresh.
        // Kept in the slot, it stayed this thread's connection for the life of
        // the thread: every later query tried a ROLLBACK on the dead socket,
        // failed it, and answered ConnectionBusy.
        //
        // So is one the server ended while it sat idle here (the pool's own
        // rule for a resident, `idleConnectionHasSpoken`: one zero-timeout
        // poll): a restart, a failover or a terminated backend writes its
        // FATAL or hangs up, and a connection nobody was using has nothing
        // else to read. Handed out, it failed this thread's next statement --
        // the first after the outage on every worker thread, however much
        // later it came (the HyperPager failure drills: a sign-in answered
        // 500 two minutes after a failover).
        //
        // And so is one past the pool's rotation rule (POOL_MAX_QUERIES,
        // POOL_MAX_LIFETIME_SECONDS -- `Pool.rotationDue`, which the release
        // below then applies and replaces it): kept, a thread's connection
        // never rotated, so after a switchover where the old primary stays up
        // read-only every worker thread's statements kept reaching it. Only
        // an IDLE connection rotates: one inside a transaction block run on
        // this thread's connection (a BEGIN sent on it) keeps it until the
        // block ends -- given back mid-block, the close would roll the block's
        // earlier statements back and its later ones would run outside it.
        //
        // Except under a transaction block: a connection that failed or was
        // ended by the server while a block was open on it is NOT replaced.
        // The replacement would run the block's next statement outside it,
        // autocommitted, and the block's COMMIT would then report success
        // for a transaction the server had already rolled back with the old
        // session. It stays in the slot, and every statement is refused by
        // name (`.lost`) until a ROLLBACK ends the block (`endLostBlock`).
        const closing = conn._pool.?.isClosing();
        if (!closing and conn._in_block) {
            if (blockLostOn(conn)) return .{ .lost = slot };
            return .{ .slot = slot };
        }
        const rotate = conn._state == .idle and conn._pool.?.rotationDue(conn);
        const closing_or_failed = closing or conn._state == .fail;
        // Asked last, so the peek's syscall is paid only by a connection that
        // would otherwise be kept. One the server ended is marked, so the
        // release replaces it without trying to reset a dead session and
        // counts it as `server_closed`.
        const spoken = !(closing_or_failed or rotate) and conn._stream.idleHasSpoken();
        if (spoken) conn._server_closed = true;
        if (closing_or_failed or rotate or spoken) {
            giveBackClaimedSlot(slot);
            return .none;
        }
        return .{ .slot = slot };
    }
    return .none;
}

/// Whether THIS thread owns a slot for `pool_handle` (atomic loads only, no
/// claim): every statement it sends on the pool then lands on that one
/// connection. A thread without one takes a pool connection per statement.
fn threadOwnsSlot(pool_handle: i64) bool {
    const tid = std.Thread.getCurrentId();
    for (&thread_slots) |*slot| {
        if (slot.owner_tid.load(.acquire) == tid and slot.pool_handle.load(.acquire) == pool_handle) return true;
    }
    return false;
}

/// Count thread_slots currently owned by a specific pool_handle.
/// Used by acquireConnByHandle's undersized-pool fast-fail check
/// (task #200) — if every connection in the pool is owned by a
/// permanent thread slot AND the current thread isn't one of them,
/// calling pool.acquire would block forever in timedWait.
///
/// The handle is versioned, so a slot still holding a connection of a closed
/// pool whose registry index has since been reused is not counted: that
/// connection belongs to the closed pool, and counting it would refuse the
/// new pool's callers as undersized while it still has one to give.
fn countThreadOwnedForPool(pool_handle: i64) usize {
    var count: usize = 0;
    for (&thread_slots) |*slot| {
        if (slot.owner_tid.load(.acquire) != 0 and slot.pool_handle.load(.acquire) == pool_handle) {
            count += 1;
        }
    }
    return count;
}

/// Whether a thread waiting in pool `pool_handle` (of `size` connections) can
/// ever be handed one: false once every connection is owned by a thread slot,
/// because a thread-owned connection is given back only when its thread ends
/// or the pool closes. Asked by the pool under its lock before every wait.
fn poolHopeless(pool_handle: i64, size: usize) bool {
    return countThreadOwnedForPool(pool_handle) >= size;
}

/// Claim an empty slot for the current thread's freshly-acquired connection.
/// Returns the slot BUSY (the claiming op is in progress — releaseAcquired
/// idles it), or null if all slots are taken (caller uses the pool path).
fn claimThreadSlot(pool_handle: i64, held: Held) ?*ThreadOwnedSlot {
    const tid = std.Thread.getCurrentId();
    for (&thread_slots) |*slot| {
        if (slot.owner_tid.load(.acquire) != 0) continue; // owned — skip fast
        // Win the op window FIRST: once we hold `busy`, neither the close
        // reaper nor a laggard owner-side probe can touch the slot while we
        // publish ownership and start the op.
        if (slot.busy.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) continue;
        if (slot.owner_tid.cmpxchgStrong(0, tid, .acq_rel, .acquire)) |_| {
            // Someone owns it after all (raced between load and claim) —
            // give the window back and keep scanning.
            slot.busy.store(false, .release);
            continue;
        }
        slot.conn = held.conn;
        slot.lease = held.lease;
        slot.pool_handle.store(pool_handle, .release);
        return slot;
    }
    return null; // All slots taken
}

/// Give back every slot thread `tid` holds for a pool that is closing. Only
/// the owner calls this. Winning the busy CAS proves the slot is not mid-op —
/// the owner may be inside one of its own queries on another slot (a Python
/// callback mid-statement that queries a second pool), and that slot's CAS
/// simply fails — and keeps the close reaper off the slot while it is given
/// back. Asked on the owner's
/// slow path, where a closed pool's leftover slot is found without a reaper
/// or a finalizer: correctness by the next touch.
fn reclaimOwnClosingSlots(tid: u64) void {
    for (&thread_slots) |*slot| {
        if (slot.owner_tid.load(.acquire) != tid) continue;
        if (slot.busy.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) continue;
        if (slot.owner_tid.load(.acquire) == tid) {
            if (slot.conn) |conn| {
                // Safe deref: the slot's checkout holds a pool reference.
                if (conn._pool.?.isClosing()) {
                    giveBack(.{ .conn = conn, .lease = slot.lease });
                    slot.conn = null;
                    slot.pool_handle.store(-1, .release);
                    slot.owner_tid.store(0, .release);
                }
            }
        }
        slot.busy.store(false, .release);
    }
}

/// Release this thread's owned connection back to the pool (explicit
/// _db_release_thread_conn). If the close reaper holds the slot right now,
/// the cleanup is already happening — nothing to do.
fn releaseThreadSlot(tid: u64, pool_handle: i64) void {
    for (&thread_slots) |*slot| {
        if (slot.owner_tid.load(.acquire) != tid or slot.pool_handle.load(.acquire) != pool_handle) continue;
        if (slot.busy.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) continue;
        if (slot.owner_tid.load(.acquire) == tid and slot.pool_handle.load(.acquire) == pool_handle) {
            if (slot.conn) |conn| {
                giveBack(.{ .conn = conn, .lease = slot.lease });
                slot.conn = null;
            }
            slot.pool_handle.store(-1, .release);
            slot.owner_tid.store(0, .release); // Make slot available
        }
        slot.busy.store(false, .release);
        return;
    }
}

/// db_close_pool: reclaim the closing pool's IDLE thread-owned connections.
/// Winning the busy CAS proves the owner is not mid-op, so returning the
/// connection is safe. A busy slot is left alone — its owner finds the pool
/// marked closing on its next use and releases the connection itself
/// (tryThreadOwned's lazy cleanup). Never steal a busy slot's connection:
/// parking it while its owner is mid-query hands one PG socket to two
/// threads (protocol corruption, observed as indefinite read hangs).
fn reapIdleThreadSlotsForPool(pool_handle: i64) void {
    for (&thread_slots) |*slot| {
        if (slot.pool_handle.load(.acquire) != pool_handle) continue;
        if (slot.busy.cmpxchgStrong(false, true, .acq_rel, .acquire) != null) continue; // mid-op → lazy cleanup
        // Revalidate under the claim (the owner may have released or lazily
        // cleaned the slot between the scan and the CAS).
        if (slot.pool_handle.load(.acquire) == pool_handle) {
            if (slot.conn) |conn| {
                giveBack(.{ .conn = conn, .lease = slot.lease });
                slot.conn = null;
            }
            slot.pool_handle.store(-1, .release);
            slot.owner_tid.store(0, .release);
        }
        slot.busy.store(false, .release);
    }
}

// ── Pinned connections for transactions ─────────────────────────────────────
// Django's atomic() needs to hold a connection across multiple execute/query calls.
// Pinned connections are acquired once and released when the transaction ends.
//
// THREAD SAFETY (free-threaded 3.14t, GIL genuinely off):
// This is a fixed-capacity, NON-REALLOCATING atomic slot array — the same model
// as `thread_slots` above. The previous ArrayListUnmanaged was a real data race:
// concurrent `_transaction_multiplexed` (offloaded to the DB executor → truly
// parallel), `server_cursor` (inline per WS-loop thread), copy_from/to and
// migrations all mutated/read it under no lock, so an `.append` realloc could
// tear the `items` slice out from under a concurrent reader (UAF), and two
// threads scanning for a null slot could both claim it (lost slot / double
// handle). A fixed array never reallocates, so the per-query hot-path read
// (`pinnedLive` / the pinned branch of `acquireConnByHandle`) is two atomic
// loads off one slot that can never observe a moved backing store. Slot
// allocation is made atomic by CAS-claiming the slot's `state` word, so
// scan-then-assign is race-free.
//
// Generations: a slot is reused by the next acquire the moment it is released,
// so a handle that named only the slot index would, once stale (a second
// release, a COPY or query arriving after the release, a handle kept past its
// transaction), name the NEXT occupant's connection — possibly mid-transaction.
// Every slot therefore carries a generation, bumped on every release, and the
// handle carries slot + generation. A handle is live only while its slot is in
// the LIVE phase at exactly the handle's generation; anything else is refused.
//
// Capacity: a pinned connection holds a real pool connection for its whole
// lifetime, so the number of simultaneously-pinned connections is bounded by the
// sum of all pool sizes; pool.acquire() blocks/fails long before this cap is
// hit in any sane configuration. 1024 static slots (~16 KiB) is comfortably
// above any realistic pool sizing.
const PINNED_SLOT_BITS = 10;
const MAX_PINNED_SLOTS = 1 << PINNED_SLOT_BITS;
/// Generation width. A pinned handle is -(payload + 2) with
/// payload = generation << PINNED_SLOT_BITS | slot, so payload < 2^62 and the
/// handle lies in [-(2^62 + 1), -2] — below -1 (disjoint from the pool indices)
/// and well inside the i64 / C long the FFI passes. The generation wraps modulo
/// 2^52: a stale handle could alias its slot's occupant only if that one slot
/// were released exactly a multiple of 2^52 times (at a million releases a
/// second, over 140 years) between the handle's release and its reuse.
const PINNED_GEN_BITS = 52;
const PINNED_GEN_MASK: u64 = (1 << PINNED_GEN_BITS) - 1;
const PINNED_PAYLOAD_LIMIT: u64 = 1 << (PINNED_GEN_BITS + PINNED_SLOT_BITS);

/// Phase in the low two bits of a slot's state word; the generation is above.
const PINNED_FREE: u64 = 0;
const PINNED_LIVE: u64 = 1;
const PINNED_RELEASING: u64 = 2;
const PINNED_PHASE_MASK: u64 = 3;

fn pinnedState(gen: u64, phase: u64) u64 {
    return (gen << 2) | phase;
}

const PinnedSlot = struct {
    // generation << 2 | phase. FREE → LIVE by CAS on claim (the sole
    // synchronization point that makes "find a free slot + assign" atomic);
    // LIVE(g) → RELEASING(g) by CAS on release (exactly one releaser of
    // generation g wins); RELEASING(g) → FREE(g + 1) once the connection is
    // out of the slot.
    state: std.atomic.Value(u64),
    // Published with .release after claiming, read with .acquire on the hot
    // path, cleared with .release on release. Optional pointer is
    // pointer-sized so it is a valid atomic type.
    conn: std.atomic.Value(?*pg.Conn),
    // The pool lease the connection was checked out under (`Conn.lease()`),
    // given back with it at release. Stored before `conn` is published and
    // read after the releaser's swap of `conn`, which order it.
    lease: std.atomic.Value(u64),
};

/// A decoded pinned handle: the slot it names and the generation it was issued
/// under.
const PinnedRef = struct {
    slot: usize,
    gen: u64,
};

// bounded: MAX_PINNED_SLOTS slots; a pin that cannot claim one is refused rather than written
// past this.
var pinned_slots: [MAX_PINNED_SLOTS]PinnedSlot = init: {
    // The comptime init loop runs MAX_PINNED_SLOTS iterations; raise the
    // backwards-branch quota above Zig's default 1000 so it evaluates.
    @setEvalBranchQuota(MAX_PINNED_SLOTS * 8);
    // bounded: the same MAX_PINNED_SLOTS, initialised at compile time.
    var slots: [MAX_PINNED_SLOTS]PinnedSlot = undefined;
    for (&slots) |*s| {
        s.* = .{
            .state = std.atomic.Value(u64).init(pinnedState(0, PINNED_FREE)),
            .conn = std.atomic.Value(?*pg.Conn).init(null),
            .lease = std.atomic.Value(u64).init(0),
        };
    }
    break :init slots;
};

/// Atomically claim the first free slot and publish `conn` into it. Returns the
/// slot and the generation the handle is issued under, or null if all slots are
/// in use. Pure array mechanics — never dereferences `conn`, never touches the
/// pool (so it is unit-testable with a fake pointer). CAS FREE(g) → LIVE(g) on
/// `state` is the sole synchronization point that makes scan-then-assign
/// atomic: only one thread can win a given slot.
fn pinnedClaimSlot(conn: *pg.Conn, lease: u64) ?PinnedRef {
    for (&pinned_slots, 0..) |*slot, i| {
        const s = slot.state.load(.acquire);
        if (s & PINNED_PHASE_MASK != PINNED_FREE) continue;
        if (slot.state.cmpxchgStrong(s, s | PINNED_LIVE, .acq_rel, .acquire)) |_| {
            continue; // CAS failed — slot claimed by another thread
        }
        // Won the slot. The lease first, then the connection with release so
        // a reader that later loads it with acquire sees a fully-constructed
        // *Conn and the lease it was pinned under.
        slot.lease.store(lease, .monotonic);
        slot.conn.store(conn, .release);
        return .{ .slot = i, .gen = s >> 2 };
    }
    return null;
}

/// Atomically vacate the slot `ref` names — only if it is live at exactly
/// `ref.gen` — and return the connection that occupied it, WITHOUT touching the
/// pool. The caller decides whether to release the returned connection. Pure
/// array mechanics; never dereferences the connection.
///
/// CAS LIVE(g) → RELEASING(g) gives generation g's release to exactly one
/// caller: a second release of the same handle, a release racing it, a handle
/// from an earlier generation, or a handle for a free slot all lose the CAS and
/// get null, so none of them can take (and hand back to the pool) a connection
/// that belongs to the slot's current occupant. Two threads that both handed a
/// connection back would overflow the pool's idle array (Pool.release writes
/// conns[_available] past the end) and corrupt the heap. The connection is
/// nulled before the slot is freed as FREE(g + 1), so no hot-path reader of the
/// next occupant's handle observes this connection, and no reader of this
/// handle can pass the generation check once the next occupant is published.
fn pinnedFreeSlot(ref: PinnedRef) ?Held {
    if (ref.slot >= pinned_slots.len) return null;
    const slot = &pinned_slots[ref.slot];
    const live = pinnedState(ref.gen, PINNED_LIVE);
    if (slot.state.cmpxchgStrong(live, pinnedState(ref.gen, PINNED_RELEASING), .acq_rel, .acquire)) |_| {
        return null;
    }
    const conn = slot.conn.swap(null, .acq_rel) orelse {
        // LIVE(g) with no connection yet: the claimant of generation g won the
        // slot and has not published its connection. This value was never
        // handed out, so it is not ours to release — put the slot back as the
        // claimant left it.
        slot.state.store(live, .release);
        return null;
    };
    // Stored before the connection was published; the swap above read that
    // publication.
    const lease = slot.lease.load(.monotonic);
    slot.state.store(pinnedState((ref.gen + 1) & PINNED_GEN_MASK, PINNED_FREE), .release);
    return .{ .conn = conn, .lease = lease };
}

fn pinnedAcquireFromPool(pool_handle: i64) ?PinnedRef {
    // Acquire directly from the NAMED pool — not through the thread-owned slot
    // path, which would hand back an already-pinned connection. A handle that
    // names no pool is refused here: a pinned connection is the transaction's
    // whole identity, and one taken from an unnamed pool would run the caller's
    // BEGIN against a database it never asked for.
    const pool = retainPoolByHandle(pool_handle) orelse {
        setNoPoolError(pool_handle);
        return null;
    };
    // Transient resolution reference (the pinned checkout holds its own).
    defer pool.unref();
    // A transaction's connection cannot be this thread's own either, so the
    // same question decides whether a wait can ever end: when every
    // connection is thread-owned (this thread's included) none comes back.
    const conn = pool.acquireUnless(pool_handle, poolHopeless) catch |err| {
        setPoolAcquireError(err, pool, pool_handle);
        return null;
    };
    trace("pinnedAcquireFromPool: pool_handle={d} pool={x} conn={x}", .{ pool_handle, @intFromPtr(pool), @intFromPtr(conn) });
    const lease = conn.lease();
    if (pinnedClaimSlot(conn, lease)) |ref| return ref;
    // All slots taken — hand the connection back rather than leak it.
    giveBack(.{ .conn = conn, .lease = lease });
    return null;
}

/// The handle Python holds for `ref`: -(payload + 2) with
/// payload = gen << PINNED_SLOT_BITS | slot. Pool handles are the registry
/// indices 0, 1, …, so the pinned space (-2, -3, …) never meets it.
fn pinnedHandleOf(ref: PinnedRef) i64 {
    const payload: u64 = ((ref.gen & PINNED_GEN_MASK) << PINNED_SLOT_BITS) | @as(u64, ref.slot);
    // checked: payload < 2^62, far inside i64.
    return -@as(i64, @intCast(payload)) - 2;
}

/// The slot and generation a pinned handle names, or null when the value is
/// not in the pinned space at all (a pool index, -1) or is past the encoding
/// (below -(2^62 + 1)).
fn pinnedRefOf(handle: i64) ?PinnedRef {
    if (handle > -2) return null;
    // checked: handle <= -2, so handle + 2 <= 0 and its negation is a
    // non-negative value no larger than maxInt(i64) - 1 (handle + 2 cannot be
    // minInt), which fits u64.
    const payload: u64 = @intCast(-(handle + 2));
    if (payload >= PINNED_PAYLOAD_LIMIT) return null;
    return .{
        // checked: masked to MAX_PINNED_SLOTS - 1 (1023), which fits usize.
        .slot = @intCast(payload & (MAX_PINNED_SLOTS - 1)),
        .gen = payload >> PINNED_SLOT_BITS,
    };
}

/// The connection `ref` names while its slot is live at exactly `ref.gen`, or
/// null. The connection is loaded BEFORE the state: a connection published by
/// a later occupant was stored after that occupant's claim, which follows the
/// FREE(g + 1) store, so a reader that sees the later connection also sees a
/// state past generation g and refuses.
fn pinnedLive(ref: PinnedRef) ?*pg.Conn {
    if (ref.slot >= pinned_slots.len) return null;
    const slot = &pinned_slots[ref.slot];
    const conn = slot.conn.load(.acquire) orelse return null;
    if (slot.state.load(.acquire) != pinnedState(ref.gen, PINNED_LIVE)) return null;
    return conn;
}

/// The live connection a pinned handle names, or a ValueError naming the handle
/// when it names none — a value outside the pinned space (a pool index, -1), a
/// value past the encoding, a slot already released, or a slot since reused
/// under a later generation.
fn pinnedConnOrRefuse(handle: i64) ?*pg.Conn {
    if (pinnedRefOf(handle)) |ref| {
        if (pinnedLive(ref)) |conn| return conn;
    }
    py.setInvalidHandle("db connection", handle);
    return null;
}

// Python C API: _db_conn_acquire(pool_handle) → pinned handle (int, < -1).
// The value returned is the handle itself, the one every query entry point
// routes on — never the raw slot index, which is also a valid pool index.
pub fn db_conn_acquire(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_h: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &pool_h) == 0) return null;
    const ref = pinnedAcquireFromPool(pool_h) orelse {
        // The pool's own answer (closed, timed out, a failed connect) when it
        // gave one; this sentence only when it did not.
        setNoConnError("Failed to acquire pinned connection");
        return null;
    };
    return py.newInt(pinnedHandleOf(ref));
}

// Python C API: _db_conn_release(handle) → None. A handle that names no live
// pinned connection — one already released, or one whose slot has since been
// reused under a later generation — is refused by name and releases nothing.
pub fn db_conn_release(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;
    const ref = pinnedRefOf(handle) orelse {
        py.setInvalidHandle("db connection", handle);
        return null;
    };
    const held = pinnedFreeSlot(ref) orelse {
        py.setInvalidHandle("db connection", handle);
        return null;
    };
    // A pinned connection is always pool-owned: return it under the lease
    // the pin was taken with.
    giveBack(held);
    return py.pyNone();
}

// Python C API: _db_conn_execute(handle, sql, params) → rowcount
pub fn db_conn_execute(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    var sql_c: [*c]const u8 = null;
    var params_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lsO", &handle, &sql_c, &params_obj) == 0) return null;

    const sql_span = std.mem.span(sql_c);
    trace("db_conn_execute: handle={d} sql={s}", .{ handle, sql_span[0..@min(sql_span.len, 120)] });
    // A ROLLBACK ends a block lost with its connection, sending nothing.
    if (isRollbackStatement(sql_span) and endLostBlock(handle)) return py.newInt(0);

    const conn = pinnedConnForStatement(handle) orelse return null;
    defer pg.cancel.statementEnds();
    const sql = std.mem.span(sql_c);

    // Extract params (nullable — Python None → SQL NULL)
    // Stack-first: 64 params on stack, heap for more
    var stack_strs: [64]?[]const u8 = undefined;
    // bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to
    // the overflow buffer and then to the heap, both sized from the input - nothing is written
    // past this.
    var stack_bufs: [64][64]u8 = undefined;
    var pbufs = initParamBufs(params_obj, &stack_strs, &stack_bufs) orelse return null;
    defer pbufs.deinit();
    // bounded: 1 KB of inline overflow for parameter text; a value that needs more takes the
    // heap allocation beside it, sized from the value.
    var overflow_stack: [1024]u8 = undefined;
    var overflow_buf: []u8 = &overflow_stack;
    var overflow_pos: usize = 0;
    var overflow_heap: ?[]u8 = null;
    defer if (overflow_heap) |hb| allocator.free(hb);
    var param_count: usize = pbufs.count;
    extractParams(params_obj, pbufs.strs, pbufs.num_bufs, &param_count, &overflow_buf, &overflow_pos, &overflow_heap, &pbufs.sequences, &pbufs.jsonb) orelse return null;

    const values = pbufs.strs[0..param_count];
    // One shape with `db_execute`: every arity ends through `execStatement`
    // (and so `Conn.readExecResponse`), its ReadyForQuery read on a server
    // error. Column names are never read here: the rows are not kept.
    const rowcount = execStatement(conn, sql, values, .{ .column_names = false }) orelse {
        setPgError(conn, "Execute failed", sql);
        return null;
    };
    return py.newInt(rowcount);
}

// ── Growable write buffer — stack first, spills to heap transparently ─────────
// Same pattern as jsonEnsureSpace/jsonWrite in main.zig, kept local to db.zig
// to avoid cross-module coupling.

fn bufEnsureSpace(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, needed: usize) bool {
    if (pos.* + needed <= buf.*.len) return true;
    const new_size = @max(buf.*.len * 2, pos.* + needed + 256);
    const new_buf = allocator.alloc(u8, new_size) catch return false;
    @memcpy(new_buf[0..pos.*], buf.*[0..pos.*]);
    if (heap_buf.*) |old| allocator.free(old);
    heap_buf.* = new_buf;
    buf.* = new_buf;
    return true;
}

fn bufWrite(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, data: []const u8) bool {
    if (!bufEnsureSpace(buf, pos, heap_buf, data.len)) return false;
    @memcpy(buf.*[pos.*..][0..data.len], data);
    pos.* += data.len;
    return true;
}

fn bufWriteByte(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, byte: u8) bool {
    if (!bufEnsureSpace(buf, pos, heap_buf, 1)) return false;
    buf.*[pos.*] = byte;
    pos.* += 1;
    return true;
}

// Helper: write str(item)'s UTF-8 into a growable buffer. Returns false on failure.
fn writePyStr(item: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    const str_obj = c.PyObject_Str(item) orelse return false;
    defer c.Py_DecRef(str_obj);
    if (c.PyUnicode_AsUTF8(str_obj)) |s| {
        return bufWrite(buf, pos, heap_buf, std.mem.span(s));
    }
    return false;
}

// Helper: write a Python object's text representation into a growable buffer.
// Returns the slice written, or null on failure.
fn pyObjToText(item: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) ?[]const u8 {
    const start = pos.*;
    if (c.PyUnicode_Check(item) != 0) {
        if (c.PyUnicode_AsUTF8(item)) |s| {
            const span = std.mem.span(s);
            if (!bufWrite(buf, pos, heap_buf, span)) return null;
        }
    } else if (c.PyBool_Check(item) != 0) {
        const val = if (item == py.pyTrue()) "true" else "false";
        if (!bufWrite(buf, pos, heap_buf, val)) return null;
    } else if (c.PyLong_Check(item) != 0) {
        // Use LongLong + overflow check (mirrors the scalar extractParams path):
        // PyLong_AsLong silently truncates a >int64 value to -1 AND leaves an
        // OverflowError set, poisoning the next native call. On overflow, clear
        // it and fall through to the exact decimal string via str().
        const val = c.PyLong_AsLongLong(item);
        if (c.PyErr_Occurred() != null) {
            c.PyErr_Clear();
            if (!writePyStr(item, buf, pos, heap_buf)) return null;
        } else {
            // bounded: the decimal form of the integer being written, and bufPrint refuses
            // rather than writing a partial number.
            var num_buf: [32]u8 = undefined;
            // bounded: the decimal form of the integer being written, and bufPrint refuses
            // rather than writing a partial number.
            const n = std.mem.print(&num_buf, "{d}", .{val}) catch return null;
            if (!bufWrite(buf, pos, heap_buf, n)) return null;
        }
    } else if (c.PyFloat_Check(item) != 0) {
        const val = c.PyFloat_AsDouble(item);
        if (std.math.isNan(val)) {
            if (!bufWrite(buf, pos, heap_buf, "NaN")) return null;
        } else if (val == std.math.inf(f64)) {
            if (!bufWrite(buf, pos, heap_buf, "Infinity")) return null;
        } else if (val == -std.math.inf(f64)) {
            if (!bufWrite(buf, pos, heap_buf, "-Infinity")) return null;
        } else {
            // {d} is shortest-round-trip decimal; large magnitudes (≳1e63)
            // need a wide temp before copying into the growable buffer.
            // bounded: 512 bytes covers an f64 in decimal including the widest exponent form,
            // and bufPrint refuses rather than writing a partial number - the catch falls back
            // to the exponent form and then to a refusal.
            var fbuf: [512]u8 = undefined;
            // bounded: 512 bytes covers an f64 in decimal including the widest exponent form,
            // and bufPrint refuses rather than writing a partial number - the catch falls back
            // to the exponent form and then to a refusal.
            const n = std.mem.print(&fbuf, "{d}", .{val}) catch
                // bounded: 512 bytes covers an f64 in decimal including the widest exponent
                // form, and bufPrint refuses rather than writing a partial number - the catch
                // falls back to the exponent form and then to a refusal.
                (std.mem.print(&fbuf, "{e}", .{val}) catch return null);
            if (!bufWrite(buf, pos, heap_buf, n)) return null;
        }
    } else {
        // Fallback: PyObject_Str → UTF-8
        if (!writePyStr(item, buf, pos, heap_buf)) return null;
    }
    return buf.*[start..pos.*];
}

/// True when the sequence can be spelled as a PostgreSQL array literal.
///
/// A Python sequence parameter has exactly one canonical spelling in this
/// driver — the array literal `{...}` — because that is the one form the
/// destination cannot be ambiguous about: an array column's `array_in` reads
/// it as an array of whatever element type the parameter resolved to, and a
/// json/jsonb parameter is sent the JSON document written from the same Python
/// value at bind time (`SequenceParams`). A flat list has always
/// been spelled that way. A NESTED list was not: it was serialized as JSON
/// instead, and only eleven hard-coded array OIDs knew to convert it back, so
/// the same value reached `uuid[]`, an enum array, `date[]` or any array type
/// this driver has no entry for as the four characters `[[1` — a malformed
/// array literal. Spelling every sequence the one way removes the list and the
/// question it was answering.
///
/// Two shapes keep the JSON spelling, because for them the array literal is
/// not a faithful carrier and the destination is a json/jsonb column anyway:
/// a sequence with a dict ANYWHERE inside it (an array element is text, so the
/// dict would arrive as a quoted string rather than an object), and a nesting
/// deeper than PostgreSQL's own MAXDIM (which no array column could hold, and
/// which a json column can). Both are exactly what they were before this.
///
/// Raggedness is not asked about. `{{1,2},{3}}` converts back to the perfectly
/// valid JSON `[[1,2],[3]]` for a json column, and for an array column the
/// server refuses it by name — which says far more about the caller's list
/// than a length check here could.
fn seqIsArrayShaped(seq: *c.PyObject, depth: u8) bool {
    if (depth >= PG_MAX_ARRAY_DIM) return false;
    const size = c.PySequence_Size(seq);
    if (size < 0) {
        if (c.PyErr_Occurred() != null) c.PyErr_Clear();
        return false;
    }
    // checked: the branch above returns for a negative size, and a sequence's length is a non-
    // negative Py_ssize_t.
    for (0..@as(usize, @intCast(size))) |j| {
        // checked: the loop index is below the sequence size PySequence_Size returned, which is
        // already a Py_ssize_t.
        const elem = c.PySequence_GetItem(seq, @intCast(j)) orelse continue;
        defer c.Py_DecRef(elem);
        // A frozendict too: as JSON it is an object, which the bind writer
        // refuses by name with its place in the list, rather than an array
        // element the array encoder could only refuse by type.
        if (py.isAnyDict(elem)) return false;
        if (c.PyList_Check(elem) != 0 or c.PyTuple_Check(elem) != 0) {
            if (!seqIsArrayShaped(elem, depth + 1)) return false;
        }
    }
    return true;
}

/// PostgreSQL's own MAXDIM — an array value may not have more than six
/// dimensions, so a nesting deeper than that is a value the server would refuse
/// anyway and is refused here before it can recurse.
const PG_MAX_ARRAY_DIM: u8 = 6;

/// True when this element's text has to be double-quoted, because bare it would
/// be read as the LITERAL's own punctuation rather than as a value.
///
/// `str(timedelta(days=2, seconds=5))` is `2 days, 0:00:05` — one value whose
/// text carries a comma, so written bare it becomes TWO array elements and the
/// caller's one-element list reaches the column as a two-element array. Empty
/// text and the word NULL are the same class: bare, they are the array
/// literal's spellings of "a zero-length unquoted element" and "SQL NULL".
fn arrayElemNeedsQuote(text: []const u8) bool {
    if (text.len == 0) return true;
    if (std.ascii.eqlIgnoreCase(text, "NULL")) return true;
    for (text) |ch| switch (ch) {
        '{', '}', '"', '\\', ',', ' ', '\t', '\n', '\r', 0x0B, 0x0C => return true,
        else => {},
    };
    return false;
}

/// Write the double-quoted form of one array element: quotes and backslashes
/// inside the value escaped, which is what a PG array literal's parser expects.
fn writeQuotedArrayElem(text: []const u8, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    if (!bufWriteByte(buf, pos, heap_buf, '"')) return false;
    for (text) |ch| {
        if (ch == '"' or ch == '\\') {
            if (!bufWriteByte(buf, pos, heap_buf, '\\')) return false;
        }
        if (!bufWriteByte(buf, pos, heap_buf, ch)) return false;
    }
    return bufWriteByte(buf, pos, heap_buf, '"');
}

/// Write a byte string as a quoted `bytea` hex literal inside an array.
///
/// The element's VALUE is `\x0102`; inside a quoted array element the leading
/// backslash is itself escaped, so the bytes written are `"\\x0102"`. This is
/// the array counterpart of the scalar `bytes` branch in `extractParams`, which
/// binds the raw slice and lets the bytea encoder send it: without it a `bytes`
/// element fell through to `PyObject_Str` and the column received the Python
/// REPR of the value — `b'\x01\x02'` — from which the original bytes cannot be
/// recovered.
fn writeByteaHexArrayElem(raw: []const u8, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    if (!bufWrite(buf, pos, heap_buf, "\"\\\\x")) return false;
    const hex = "0123456789abcdef";
    for (raw) |b| {
        // bounded: both indices are a byte narrowed to four bits, so each is in 0..15 — inside
        // the sixteen-character digit table on the line above.
        if (!bufWriteByte(buf, pos, heap_buf, hex[b >> 4])) return false;
        // bounded: both indices are a byte narrowed to four bits, so each is in 0..15 — inside
        // the sixteen-character digit table above.
        if (!bufWriteByte(buf, pos, heap_buf, hex[b & 0x0F])) return false;
    }
    return bufWriteByte(buf, pos, heap_buf, '"');
}

/// A type this process has no array encoding for is a REFUSAL naming the type.
///
/// The fall-through used to be `PyObject_Str`, which is a Python object's
/// `repr` for everything that does not define `__str__` — so a `bytes` element
/// reached a `bytea[]` column as the seven characters of `b'\x01\x02'`, an enum
/// member reached a `text[]` column as `Colour.RED`, and an arbitrary object
/// reached whatever column it was bound to as `<x object at 0x…>`. Each of
/// those is a well-formed row holding something the caller never passed, which
/// nothing downstream can tell from data. `TypeError` because the answer is
/// about the element's TYPE, and it names both the type and the position so a
/// caller with a long list knows which value to look at.
fn refuseArrayElem(elem: *c.PyObject, index: usize) bool {
    if (c.PyErr_Occurred() != null) c.PyErr_Clear();
    const tname = c.Py_TYPE(elem).*.tp_name;
    py.setTypeError(
        "element {d} of a list parameter is a {s}, which has no PostgreSQL array encoding; " ++
            "pass its PostgreSQL text form as a str",
        .{ index, std.mem.span(tname) },
    );
    return false;
}

/// Write one element of a PostgreSQL array literal. False means refused, with
/// the Python error already set.
fn writePgArrayElement(
    elem: *c.PyObject,
    index: usize,
    depth: u8,
    buf: *[]u8,
    pos: *usize,
    heap_buf: *?[]u8,
) bool {
    if (elem == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct))) {
        return bufWrite(buf, pos, heap_buf, "NULL");
    }
    if (c.PyUnicode_Check(elem) != 0) {
        var slen: c.Py_ssize_t = 0;
        const s = c.PyUnicode_AsUTF8AndSize(elem, &slen) orelse {
            if (c.PyErr_Occurred() != null) c.PyErr_Clear();
            py.setValueError(
                "element {d} of a list parameter is a str that is not encodable as UTF-8 " ++
                    "(a lone surrogate?)",
                .{index},
            );
            return false;
        };
        // checked: PyUnicode_AsUTF8AndSize reports a non-negative length beside the pointer it
        // returns, and it returned one on this line.
        return writeQuotedArrayElem(@as([*c]const u8, s)[0..@intCast(slen)], buf, pos, heap_buf);
    }
    if (c.PyBytes_Check(elem) != 0) {
        const n = c.PyBytes_Size(elem);
        const p = c.PyBytes_AsString(elem);
        if (p == null or n < 0) return refuseArrayElem(elem, index);
        // checked: the branch above returns for a negative size or a null buffer.
        return writeByteaHexArrayElem(@as([*c]const u8, @ptrCast(p))[0..@intCast(n)], buf, pos, heap_buf);
    }
    if (c.PyByteArray_Check(elem) != 0) {
        const n = c.PyByteArray_Size(elem);
        const p = c.PyByteArray_AsString(elem);
        if (p == null or n < 0) return refuseArrayElem(elem, index);
        // checked: the branch above returns for a negative size or a null buffer.
        return writeByteaHexArrayElem(@as([*c]const u8, @ptrCast(p))[0..@intCast(n)], buf, pos, heap_buf);
    }
    if (c.PyList_Check(elem) != 0 or c.PyTuple_Check(elem) != 0) {
        if (depth >= PG_MAX_ARRAY_DIM) {
            py.setValueError(
                "a list parameter nests deeper than the {d} dimensions a PostgreSQL array has",
                .{PG_MAX_ARRAY_DIM},
            );
            return false;
        }
        return pyListToPgArrayDepth(elem, depth + 1, buf, pos, heap_buf) != null;
    }
    // Bool before Long — a Python bool IS an int — then the numerics, each of
    // which `pyObjToText` writes as the bare token PG array syntax wants.
    if (c.PyBool_Check(elem) != 0 or c.PyLong_Check(elem) != 0 or c.PyFloat_Check(elem) != 0) {
        return pyObjToText(elem, buf, pos, heap_buf) != null;
    }
    // A dict has no PostgreSQL array spelling of its own, so it goes in as the
    // quoted JSON document it is — written here rather than by json.dumps, so
    // an array of dicts costs no shared reference counts at all.
    if (c.PyDict_Check(elem) != 0) {
        var json_text: JsonParamText = .{};
        defer json_text.deinit();
        const document = json_text.build(elem) orelse return false;
        return writeQuotedArrayElem(document, buf, pos, heap_buf);
    }
    // An enum member is its VALUE, which is the same unwrap `Database._prep_args`
    // performs for a scalar parameter — `str(member)` is "Colour.RED" while the
    // column holds "red".
    if (isEnumMember(elem)) {
        const inner = c.PyObject_GetAttr(elem, pynames.get(._value_)) orelse return false;
        defer c.Py_DecRef(inner);
        if (depth >= PG_MAX_ARRAY_DIM) {
            py.setValueError("an enum member's value nests deeper than {d} levels", .{PG_MAX_ARRAY_DIM});
            return false;
        }
        return writePgArrayElement(inner, index, depth + 1, buf, pos, heap_buf);
    }
    // The types whose `str()` IS the PostgreSQL text form of the value, which is
    // how the scalar bind path sends them too — quoted when that text carries
    // the literal's own punctuation. A Jsonb is one: its str() is its
    // document, which a `jsonb[]` element parses.
    if (isPgTextType(elem) or isJsonbParam(elem)) {
        const str_obj = c.PyObject_Str(elem) orelse return false;
        defer c.Py_DecRef(str_obj);
        var slen: c.Py_ssize_t = 0;
        const s = c.PyUnicode_AsUTF8AndSize(str_obj, &slen) orelse return false;
        // checked: PyUnicode_AsUTF8AndSize reports a non-negative length beside the pointer it
        // returns, and it returned one on the line above.
        const text = @as([*c]const u8, s)[0..@intCast(slen)];
        if (arrayElemNeedsQuote(text)) return writeQuotedArrayElem(text, buf, pos, heap_buf);
        return bufWrite(buf, pos, heap_buf, text);
    }
    return refuseArrayElem(elem, index);
}

// Helper: convert a Python list/tuple to a PostgreSQL array literal: {val1,val2,...}
// Every element is encoded by the rule its TYPE names, and a type with no rule
// is refused (see `refuseArrayElem`) rather than substituted by its repr.
fn pyListToPgArray(seq: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) ?ParamSpan {
    return pyListToPgArrayDepth(seq, 0, buf, pos, heap_buf);
}

fn pyListToPgArrayDepth(seq: *c.PyObject, depth: u8, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) ?ParamSpan {
    const start = pos.*;
    const size = c.PySequence_Size(seq);
    if (size < 0) return null;

    if (!bufWriteByte(buf, pos, heap_buf, '{')) return null;

    // checked: the branch above returns for a negative size, and a sequence's length is a non-
    // negative Py_ssize_t.
    for (0..@as(usize, @intCast(size))) |j| {
        if (j > 0) {
            if (!bufWriteByte(buf, pos, heap_buf, ',')) return null;
        }
        // checked: the loop index is below the sequence size PySequence_Size returned, which is
        // already a Py_ssize_t.
        const elem_owned = c.PySequence_GetItem(seq, @intCast(j)) orelse return null;
        defer c.Py_DecRef(elem_owned);
        if (!writePgArrayElement(elem_owned, j, depth, buf, pos, heap_buf)) return null;
    }

    if (!bufWriteByte(buf, pos, heap_buf, '}')) return null;
    // An offset, not a slice: a later parameter's encoding may grow (and so
    // move) this buffer before the caller uses it.
    return .{ .overflow = .{ .start = start, .len = pos.* - start } };
}

// Helper: extract params from Python list into nullable string array.
// Python None → SQL NULL (wire protocol NULL), everything else → text string.
// Uses a growable buffer for values that exceed the 64-byte per-slot static buffers
// (long strings, array literals, etc.).
/// Extract query parameters from a Python sequence into string slices.
/// Uses stack buffers for <=64 params (common case), heap-allocates for more.
/// Caller provides slices sized to the actual param count.
/// Store a byte span as a bound param value: into the 64-byte per-param stack
/// buffer when it fits, else appended to the growable overflow buffer. Returns
/// the stored slice (valid for the query's lifetime) or "" on alloc failure.
/// Where a parameter's bytes live until every parameter has been encoded.
///
/// A slice into the overflow buffer cannot be stored across the encoding of
/// another parameter: growing the buffer frees the old allocation, so the
/// slice would point into freed memory and whatever the allocator put there
/// would go on the wire. An offset survives the move; `resolve` turns it back
/// into a slice once the buffer has stopped moving.
const ParamSpan = union(enum) {
    /// Already stable: a per-parameter fixed buffer, or a static string.
    fixed: []const u8,
    /// Lives in the overflow buffer at [start, start+len).
    overflow: struct { start: usize, len: usize },

    fn resolve(self: ParamSpan, overflow_buf: []const u8) []const u8 {
        return switch (self) {
            .fixed => |sl| sl,
            .overflow => |o| overflow_buf[o.start .. o.start + o.len],
        };
    }
};

/// A parameter this process cannot encode is a REFUSAL, not a substitute.
///
/// Every failure branch in `extractParams` used to assign the parameter an
/// empty string, or `"{}"`, or `"[]"` — a value the caller never passed, on a
/// statement that then ran. An INSERT wrote `''` where the caller's value
/// should have been; an UPDATE ... WHERE token = $1 matched a different row, or
/// none. Nothing raised, nothing logged, and the only evidence was in the
/// table afterwards.
///
/// The reachable case is not out of memory. `PyUnicode_AsUTF8AndSize` refuses
/// a `str` containing a lone surrogate — which is what you get from
/// `surrogateescape`-decoded bytes, from a JSON document carrying `\ud800`, or
/// from any round trip through a filesystem name — so a perfectly ordinary
/// query parameter became `''` on its way to the database. It also left the
/// UnicodeEncodeError pending, to be discovered by whatever Python call came
/// next on that thread.
///
/// `ValueError` naming the parameter's index, because this is bad input and
/// the index is the only thing that says WHICH of the caller's values could
/// not be sent.
fn refuseParam(index: usize, comptime why: []const u8) ?void {
    if (c.PyErr_Occurred() != null) c.PyErr_Clear();
    py.setValueError("parameter {d}: " ++ why, .{index});
    return null;
}

/// A parameter the JSON writer refused, reported with the index AND the
/// writer's own account of the value.
///
/// The writer names the VALUE — which float has no JSON form, which key type,
/// how deep the nesting went — because that is what the caller has to change.
/// `refuseParam` names the INDEX, which is what says which of the caller's
/// values it was. A dict parameter can fail for a reason three levels inside
/// it, where neither half is enough on its own, so this composes the two into
/// one message rather than discarding the writer's.
fn refuseJsonParam(index: usize, comptime fallback: []const u8) ?void {
    const raised = c.PyErr_GetRaisedException() orelse return refuseParam(index, fallback);
    defer c.Py_DecRef(raised);
    const text = c.PyObject_Str(raised) orelse {
        c.PyErr_Clear();
        return refuseParam(index, fallback);
    };
    defer c.Py_DecRef(text);
    // Composed as a Python string, not through `setValueError`: that quotes a
    // text argument by its first 256 bytes, and the writer's account puts
    // the location first (`at ['a'][2]...`, up to its own 400-character
    // cap) and the reason last, so a clip there keeps where the value sat
    // and drops what is wrong with it. The writer already bounds its
    // message — the location is elided past its cap and a value's repr is
    // quoted to 80 characters — so it passes whole.
    const msg = c.PyUnicode_FromFormat("parameter %zu: %U", index, text) orelse {
        c.PyErr_Clear();
        return refuseParam(index, fallback);
    };
    defer c.Py_DecRef(msg);
    c.PyErr_SetObject(c.PyExc_ValueError, msg);
    return null;
}

/// The JSON document one Python value has, written by this extension's own
/// serializer into a buffer that lives exactly as long as the bind.
///
/// The three sites that need JSON for a parameter used to call
/// `json.dumps` through the C API: an import (a `sys.modules` lookup plus a
/// reference count on the shared module object) and a reference count on the
/// shared `dumps` callable, per dict, on the query path. Under free-threading
/// those two shared counts are contended by every worker writing JSONB at
/// once, which is the whole cost this replaces — and the writer produces the
/// bytes without building a Python str to throw away either.
///
/// The document is copied out before this goes out of scope, because the
/// parameter buffers grow through a different allocator than the writer's.
const JsonParamText = struct {
    // bounded: the first 512 bytes of the document, which is every dict a row typically carries;
    // the writer grows to a heap buffer sized from the document past that, and `deinit` frees it.
    stack: [512]u8 = undefined,
    buf: []u8 = &.{},
    heap: ?[]u8 = null,

    /// The value's JSON bytes, or null with a Python exception set naming why
    /// the value has no JSON form.
    fn build(self: *JsonParamText, value: *c.PyObject) ?[]const u8 {
        self.buf = &self.stack;
        var pos: usize = 0;
        if (!json_writer.serializeForBind(value, &self.buf, &pos, &self.heap)) return null;
        return self.buf[0..pos];
    }

    fn deinit(self: *JsonParamText) void {
        if (self.heap) |grown| json_writer.freeGrown(grown);
    }
};

/// The JSON side of one sequence parameter: the Python value it is written
/// from, held for the statement, and the document once a json/jsonb
/// parameter has asked for it.
///
/// It is written at bind time, not at extraction, because only then is the
/// parameter's type known — and nearly every sequence parameter is an array
/// (`col = ANY($1)`), which never asks. A value the JSON writer refuses (a
/// NaN, bytes, a non-str key) is refused only if the parameter IS json:
/// `[nan]` is a perfectly good float8[].
const SequenceJson = struct {
    /// Owned reference, released by `SequenceParams.deinit`.
    obj: *c.PyObject,
    /// The parameter's position, for resolving its literal once encoding ends.
    index: usize,
    text: JsonParamText = .{},
    document: ?[]const u8 = null,

    fn write(context: *anyopaque) error{BindRefused}![]const u8 {
        const self: *SequenceJson = @ptrCast(@alignCast(context));
        if (self.document) |d| return d;
        if (self.text.build(self.obj)) |d| {
            self.document = d;
            return d;
        }
        // The writer named the value it refused; that sentence is the refusal.
        const raised = c.PyErr_GetRaisedException() orelse
            return pg.types.refuseBind("a sequence bound to a json parameter has no JSON form", .{});
        defer c.Py_DecRef(raised);
        const text = c.PyObject_Str(raised) orelse {
            c.PyErr_Clear();
            return pg.types.refuseBind("a sequence bound to a json parameter has no JSON form", .{});
        };
        defer c.Py_DecRef(text);
        var tlen: c.Py_ssize_t = 0;
        const tptr = c.PyUnicode_AsUTF8AndSize(text, &tlen) orelse {
            c.PyErr_Clear();
            return pg.types.refuseBind("a sequence bound to a json parameter has no JSON form", .{});
        };
        // checked: PyUnicode_AsUTF8AndSize reports a non-negative length beside the pointer it
        // returns, and it returned one on the line above.
        return pg.types.refuseBind("{s}", .{tptr[0..@intCast(tlen)]});
    }
};

/// Every sequence parameter of one statement, published to the bind layer
/// (`pg.types.sequence_params`) for exactly as long as the statement's
/// parameter buffers live.
const SequenceParams = struct {
    json: []SequenceJson = &.{},
    published: []pg.types.SequenceParam = &.{},
    len: usize = 0,

    fn add(self: *SequenceParams, obj: *c.PyObject, index: usize, param_count: usize) bool {
        if (self.json.len == 0) {
            self.json = allocator.alloc(SequenceJson, param_count) catch return false;
            self.published = allocator.alloc(pg.types.SequenceParam, param_count) catch {
                allocator.free(self.json);
                self.json = &.{};
                return false;
            };
        }
        c.Py_IncRef(obj);
        self.json[self.len] = .{ .obj = obj, .index = index };
        self.len += 1;
        return true;
    }

    /// Hand the bind layer each sequence's literal, once every parameter's
    /// bytes have stopped moving.
    fn publish(self: *SequenceParams, param_strs: []const ?[]const u8) void {
        if (self.len == 0) return;
        for (self.json[0..self.len], self.published[0..self.len]) |*s, *p| {
            p.* = .{
                // checked: a sequence parameter is never SQL NULL — extraction stored its literal.
                .literal = param_strs[s.index].?,
                .context = s,
                .json_document = SequenceJson.write,
            };
        }
        pg.types.sequence_params = self.published[0..self.len];
    }

    fn deinit(self: *SequenceParams) void {
        if (self.json.len == 0) return;
        if (pg.types.sequence_params.ptr == self.published.ptr) pg.types.sequence_params = &.{};
        for (self.json[0..self.len]) |*s| {
            s.text.deinit();
            c.Py_DecRef(s.obj);
        }
        allocator.free(self.json);
        allocator.free(self.published);
        self.* = .{};
    }
};

/// Store one encoded parameter, or null when it will not fit anywhere. Null is
/// a refusal the caller must propagate — never a shorter or emptier value.
// bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to the
// overflow buffer and then to the heap, both sized from the input - nothing is written past
// this.
fn storeParamStr(span: []const u8, str_buf: *[64]u8, overflow_buf: *[]u8, overflow_pos: *usize, overflow_heap: *?[]u8) ?ParamSpan {
    if (span.len <= str_buf.len) {
        @memcpy(str_buf[0..span.len], span);
        return .{ .fixed = str_buf[0..span.len] };
    }
    const start = overflow_pos.*;
    if (bufWrite(overflow_buf, overflow_pos, overflow_heap, span)) {
        return .{ .overflow = .{ .start = start, .len = overflow_pos.* - start } };
    }
    return null;
}

// bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to the
// overflow buffer and then to the heap, both sized from the input - nothing is written past
// this.
fn extractParams(params_obj: ?*c.PyObject, param_strs: []?[]const u8, str_bufs: [][64]u8, param_count: *usize, overflow_buf: *[]u8, overflow_pos: *usize, overflow_heap: *?[]u8, sequences: *SequenceParams, jsonb: *JsonbParams) ?void {
    if (params_obj) |plist| {
        // PySequence_Size/GetItem work on list, tuple, and any sequence — no branching
        const size = c.PySequence_Size(plist);
        if (size < 0) return {}; // Not a sequence — treat as no params
        // checked: the line above returns for a negative size, so the count is non-negative and a
        // Py_ssize_t converts exactly to a usize.
        param_count.* = @intCast(size);
        if (param_count.* > param_strs.len) {
            py.setError("Too many parameters ({d}, buffer {d})", .{ param_count.*, param_strs.len });
            return null;
        }
        if (param_count.* > 0) {
            // Anything written to the growable overflow buffer is recorded as
            // an OFFSET here rather than as a slice. Growing that buffer frees
            // the old allocation, so a slice taken while encoding parameter 3
            // would dangle the moment parameter 4 needed more room — and the
            // bytes that went on the wire would be whatever the allocator had
            // since put at that address. Offsets survive the move; they are
            // resolved below, after the last parameter is encoded.
            const spans = allocator.alloc(?ParamSpan, param_count.*) catch {
                py.setError("Out of memory encoding {d} parameters", .{param_count.*});
                return null;
            };
            defer allocator.free(spans);
            @memset(spans, null);

            for (0..param_count.*) |i| {
                // checked: the loop index is below the parameter count, which came from PySequence_Size and
                // is already a Py_ssize_t.
                const item_owned = c.PySequence_GetItem(plist, @intCast(i)) orelse
                    return refuseParam(i, "could not be read from the sequence");
                defer c.Py_DecRef(item_owned); // GetItem returns new ref
                const item = item_owned;
                if (item == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct))) {
                    // Python None → SQL NULL (wire protocol -1 length)
                    param_strs[i] = null;
                } else if (c.PyUnicode_Check(item) != 0) {
                    // AsUTF8AndSize (not AsUTF8 + span) so an embedded NUL isn't
                    // silently truncated — PG rejects \x00 in text itself, so we
                    // surface its error instead of dropping the tail. The pointer
                    // stays valid because the params list keeps `item` alive.
                    var slen: c.Py_ssize_t = 0;
                    if (c.PyUnicode_AsUTF8AndSize(item, &slen)) |s| {
                        param_strs[i] = @as([*c]const u8, s)[0..@intCast(slen)];
                    } else {
                        return refuseParam(i, "is a str that is not encodable as UTF-8 (a lone surrogate?)");
                    }
                } else if (c.PyBytes_Check(item) != 0) {
                    // bytes → raw byte slice. The pg layer's bindSlice sends this
                    // verbatim via the binary Bytea encoder once Describe resolves
                    // the param OID to bytea (17), so binary values round-trip
                    // losslessly (was: fell through to PyObject_Str → the ASCII of
                    // the Python repr b'\x00\x01\xff', corrupting the value).
                    // The pointer stays valid because the params list keeps `item`
                    // alive for the query; a slice length carries embedded NULs.
                    const n = c.PyBytes_Size(item);
                    const p = c.PyBytes_AsString(item);
                    if (p != null and n >= 0) {
                        // checked: the condition on the line above refused a negative length, and PyBytes_Size
                        // reports the buffer PyBytes_AsString returned.
                        param_strs[i] = @as([*c]const u8, @ptrCast(p))[0..@intCast(n)];
                    } else {
                        return refuseParam(i, "is bytes whose buffer could not be read");
                    }
                } else if (c.PyByteArray_Check(item) != 0) {
                    // Mutable buffer — copy the bytes so a later resize can't
                    // dangle the slice; PG binds it verbatim as bytea (see above).
                    const n = c.PyByteArray_Size(item);
                    const p = c.PyByteArray_AsString(item);
                    if (p != null and n >= 0) {
                        // checked: the same non-negative PyBytes_Size length, tested on the line above, describing
                        // the buffer this slice is taken from.
                        const raw = @as([*c]const u8, @ptrCast(p))[0..@intCast(n)];
                        spans[i] = storeParamStr(raw, &str_bufs[i], overflow_buf, overflow_pos, overflow_heap) orelse
                            return refuseParam(i, "is a bytearray too large to encode");
                    } else {
                        return refuseParam(i, "is a bytearray whose buffer could not be read");
                    }
                } else if (py.isAnyDict(item)) {
                    // Python dict → the JSON document a json/jsonb column
                    // holds, written by this extension's own serializer.
                    // A frozendict comes here too, so the bind writer refuses
                    // it by name (a stored document reads back as a dict);
                    // past this chain it reached the `str()` fallback and was
                    // sent as its repr.
                    var json_text: JsonParamText = .{};
                    defer json_text.deinit();
                    const document = json_text.build(item) orelse
                        return refuseJsonParam(i, "is a mapping that has no JSON form");
                    spans[i] = storeParamStr(document, &str_bufs[i], overflow_buf, overflow_pos, overflow_heap) orelse
                        return refuseParam(i, "is a dict whose JSON form was too large to encode");
                } else if (c.PyList_Check(item) != 0 or c.PyTuple_Check(item) != 0) {
                    // A non-empty sequence of scalars, however deeply nested, has two
                    // spellings until the server says what the parameter is: the PostgreSQL
                    // array literal `{a,b}` / `{{a,b},{c,d}}`, which an array column of ANY
                    // element type parses with array_in, and its JSON document, for a
                    // json/jsonb column. The literal is stored here; the value is registered
                    // (`SequenceParams`) so bind writes the JSON document from the value
                    // itself when the OID is json/jsonb — never rebuilt from the literal's
                    // untyped text, which read 1.0 back as 1 and NaN as "NaN". A sequence
                    // holding a dict, or nested deeper than a PostgreSQL array can be, is a
                    // JSON structure only — the array literal would carry a dict as quoted
                    // text and could not carry the depth at all.
                    //
                    // An EMPTY sequence is neither. It has no element to take a type from, and
                    // both spellings collide with something else at a text-only bind path: `[]`
                    // is an ordinary two-character string and `{}` is the JSON form of an empty
                    // dict. So it is not spelled here at all — it is marked, and resolved
                    // against the parameter OID the server described, in types.zig's bindSlice.
                    const seq_len = c.PySequence_Size(item);
                    if (seq_len < 0) return refuseParam(i, "is a sequence whose length could not be read");
                    if (seq_len == 0) {
                        param_strs[i] = pg.types.empty_sequence_param;
                    } else if (!seqIsArrayShaped(item, 0)) {
                        var json_text: JsonParamText = .{};
                        defer json_text.deinit();
                        const document = json_text.build(item) orelse
                            return refuseJsonParam(i, "is a sequence that has no JSON form");
                        spans[i] = storeParamStr(document, &str_bufs[i], overflow_buf, overflow_pos, overflow_heap) orelse
                            return refuseParam(i, "is a sequence whose JSON form was too large to encode");
                    } else {
                        // Scalar list/tuple → PostgreSQL array literal: {val1,val2,...}
                        spans[i] = pyListToPgArray(item, overflow_buf, overflow_pos, overflow_heap) orelse {
                            // The array encoder refuses by naming the ELEMENT and
                            // its type, which is what a caller with a long list
                            // needs; only a silent failure (the allocator's) is
                            // reported at the parameter level.
                            if (c.PyErr_Occurred() != null) return null;
                            return refuseParam(i, "is a list whose PostgreSQL array form could not be built");
                        };
                        if (!sequences.add(item, i, param_count.*))
                            return refuseParam(i, "is a list that could not be registered for binding (out of memory)");
                    }
                } else if (c.PyBool_Check(item) != 0) {
                    // Bool check MUST come before Long check (Python bools are ints)
                    param_strs[i] = if (item == py.pyTrue()) "true" else "false";
                } else if (c.PyLong_Check(item) != 0) {
                    const val = c.PyLong_AsLongLong(item);
                    if (c.PyErr_Occurred() != null) {
                        // Value exceeds int64 (e.g. a NUMERIC-bound big int).
                        // PyLong_AsLongLong returned -1 and set OverflowError —
                        // clear it (else it poisons the next native call) and
                        // fall back to the exact decimal string via str().
                        c.PyErr_Clear();
                        const str_obj = c.PyObject_Str(item) orelse
                            return refuseParam(i, "is an int too large for i64 whose str() raised");
                        defer c.Py_DecRef(str_obj);
                        if (c.PyUnicode_AsUTF8(str_obj)) |s| {
                            spans[i] = storeParamStr(std.mem.span(s), &str_bufs[i], overflow_buf, overflow_pos, overflow_heap) orelse
                                return refuseParam(i, "is an int whose decimal form was too large to encode");
                        } else {
                            return refuseParam(i, "is an int whose decimal form is not encodable as UTF-8");
                        }
                    } else {
                        // bounded: the widest decimal an i64 has is 20 characters
                        // with its sign, so the 64-byte per-parameter buffer can
                        // never be the reason this fails.
                        const n = std.mem.print(&str_bufs[i], "{d}", .{val}) catch
                            return refuseParam(i, "is an int whose decimal form did not fit");
                        param_strs[i] = n;
                    }
                } else if (c.PyFloat_Check(item) != 0) {
                    const val = c.PyFloat_AsDouble(item);
                    if (std.math.isNan(val)) {
                        param_strs[i] = "NaN";
                    } else if (val == std.math.inf(f64)) {
                        param_strs[i] = "Infinity";
                    } else if (val == -std.math.inf(f64)) {
                        param_strs[i] = "-Infinity";
                    } else {
                        // {d} for a finite float is decimal; a large magnitude
                        // (≳1e63) overflows the 64-byte per-param buffer, so
                        // format into a wide temp and store via the overflow path
                        // (was: bufPrint error → "" → PG syntax error).
                        // bounded: an f64's widest decimal form is a few hundred
                        // characters and the exponent form is under thirty, so
                        // one of the two always fits 512; a value that somehow
                        // fits neither is refused rather than sent as "".
                        var fbuf: [512]u8 = undefined;
                        // bounded: 512 bytes covers an f64 in decimal including the widest
                        // exponent form, and bufPrint refuses rather than writing a partial
                        // number - the catch falls back to the exponent form and then to a
                        // refusal.
                        const n = std.mem.print(&fbuf, "{d}", .{val}) catch
                            // bounded: 512 bytes covers an f64 in decimal including the widest
                            // exponent form, and bufPrint refuses rather than writing a partial
                            // number - the catch falls back to the exponent form and then to a
                            // refusal.
                            (std.mem.print(&fbuf, "{e}", .{val}) catch
                                return refuseParam(i, "is a float with no representable decimal form"));
                        spans[i] = storeParamStr(n, &str_bufs[i], overflow_buf, overflow_pos, overflow_heap) orelse
                            return refuseParam(i, "is a float whose decimal form was too large to encode");
                    }
                } else {
                    // A datetime, date or time binds as the text str() gives it,
                    // written here (time_ops.isoformatNative, `T` → ` ` for a
                    // datetime: str() is isoformat(sep=" ")). Through str() it
                    // asked the value's tzinfo for its offset by a name built per
                    // call, whose lookup queued every thread on one reference-count
                    // merge lock: a StatusTimeline "now" bound on HyperNews
                    // /forums, 4,938 of the run's 7,358 lock waits. A tzinfo the
                    // native writer cannot answer (not a fixed offset) and a
                    // subclass still go through str(), unchanged.
                    if (time_ops.isExactIsoType(item)) {
                        var iso_buf: [time_ops.ISOFORMAT_MAX]u8 = undefined;
                        if (time_ops.isoformatNative(item, &iso_buf)) |iso| {
                            // bounded: ISOFORMAT_MAX (42) is under the 64-byte
                            // per-parameter buffer, asserted at compile time.
                            comptime std.debug.assert(time_ops.ISOFORMAT_MAX <= 64);
                            @memcpy(str_bufs[i][0..iso.len], iso);
                            if (iso.len > 10 and str_bufs[i][10] == 'T') str_bufs[i][10] = ' ';
                            spans[i] = .{ .fixed = str_bufs[i][0..iso.len] };
                            continue;
                        }
                    }
                    // A Jsonb's str() is its document; its position is recorded so
                    // the parameter is declared jsonb (`computeParamOids`).
                    if (isJsonbParam(item)) {
                        jsonb.positions.append(allocator, i) catch
                            return refuseParam(i, "is a Jsonb that could not be recorded (out of memory)");
                    }
                    // Fallback: PyObject_Str → copy into str_bufs if fits, overflow buffer otherwise
                    const str_obj = c.PyObject_Str(item) orelse
                        return refuseParam(i, "has a str() that raised");
                    defer c.Py_DecRef(str_obj);
                    if (c.PyUnicode_AsUTF8(str_obj)) |s| {
                        const span = std.mem.span(s);
                        if (span.len <= 64) {
                            @memcpy(str_bufs[i][0..span.len], span);
                            spans[i] = .{ .fixed = str_bufs[i][0..span.len] };
                        } else {
                            // Overflow: an offset, resolved after the loop.
                            const start = overflow_pos.*;
                            if (bufWrite(overflow_buf, overflow_pos, overflow_heap, span)) {
                                spans[i] = .{ .overflow = .{ .start = start, .len = overflow_pos.* - start } };
                            } else {
                                return refuseParam(i, "has a str() too large to encode");
                            }
                        }
                    } else {
                        return refuseParam(i, "has a str() that is not encodable as UTF-8");
                    }
                }
            }

            // The buffer has stopped moving: turn the recorded offsets into
            // the slices that go on the wire.
            for (0..param_count.*) |i| {
                if (spans[i]) |span| param_strs[i] = span.resolve(overflow_buf.*);
            }
            sequences.publish(param_strs[0..param_count.*]);
        }
    }
    return {};
}

// ── Inferred Parse-time parameter type OIDs ─────────────────────────────────
// db_query* serialize every param as TEXT with no declared type, so the Parse
// message historically declared ZERO param types and let PostgreSQL infer them
// from context. That inference resolves the WRONG type for
// `col = ANY(ARRAY[$1,$2,...])`: the ARRAY constructor pins its element type
// from the (unknown) params to `text` BEFORE the outer `col = ANY(...)` can
// propagate the column type, producing `integer = text` (no such operator).
//
// Fix: declare a concrete type OID for the params whose Python runtime type
// maps unambiguously to a PostgreSQL scalar — int→int8, float→float8,
// bool→bool. int8 coerces to int2/int4/int8/numeric/float in every normal
// comparison and is what asyncpg/psycopg send for a Python int, so scalar
// shapes (`id = $1`, INSERTs, etc.) keep working AND the ARRAY element type is
// now `int8[]`, giving `int4 = ANY(int8[])`. Everything else — str, None,
// bytes, dict, list, Decimal, datetime, uuid-as-str — stays 0 (inferred) so
// its text→target coercion is preserved unchanged.
const PG_OID_BOOL: i32 = 16;
const PG_OID_INT8: i32 = 20;
const PG_OID_FLOAT8: i32 = 701;
const PG_OID_JSONB: i32 = 3802;

/// The platform's jsonb parameter type (`hyperdjango.db.pgzig_connection.Jsonb`,
/// what `database.jsonb_param` returns), registered once by
/// `_db_register_jsonb_type` when `hyperdjango.database` is imported, and kept
/// for the process. A value of exactly this type binds its document typed
/// jsonb, so it is jsonb in every SQL context — `SELECT $1`,
/// `jsonb_typeof($1)` — not only where a column would coerce it.
var jsonb_param_type: ?*c.PyObject = null;

fn isJsonbParam(item: *c.PyObject) bool {
    const t = @atomicLoad(?*c.PyObject, &jsonb_param_type, .acquire) orelse return false;
    const tp: *c.PyObject = @ptrCast(c.Py_TYPE(item));
    return tp == t;
}

/// The positions, ascending, at which `extractParams` met a `Jsonb`. Empty
/// (and unallocated) for nearly every query.
const JsonbParams = struct {
    positions: std.ArrayList(usize) = .empty,

    fn deinit(self: *JsonbParams) void {
        self.positions.deinit(allocator);
    }
};

/// _db_register_jsonb_type(cls) — the class whose instances bind as typed
/// jsonb documents. Called once, by `hyperdjango.database` at import; a second
/// call with the same class is a no-op and another class is refused.
pub fn db_register_jsonb_type(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var cls: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &cls) == 0) return null;
    const t = cls orelse return null;
    if (c.PyType_Check(t) == 0) {
        py.setTypeError("_db_register_jsonb_type: expected a class", .{});
        return null;
    }
    c.Py_IncRef(t);
    if (@cmpxchgStrong(?*c.PyObject, &jsonb_param_type, null, t, .acq_rel, .acquire)) |existing| {
        c.Py_DecRef(t);
        if (existing != t) {
            py.setValueError("_db_register_jsonb_type: a different jsonb parameter type is already registered", .{});
            return null;
        }
    }
    return py.pyNone();
}

const ParamOids = struct {
    // null → declare nothing (byte-for-byte the historical zero-type Parse).
    oids: ?[]const i32 = null,
    heap: ?[]i32 = null, // non-null when spilled to the heap; caller frees

    fn deinit(self: *ParamOids) void {
        if (self.heap) |h| allocator.free(h);
    }
};

/// Scan `sql` and mark, in `mask`, the 1-based positions of every `$N`
/// placeholder that appears lexically INSIDE an `ARRAY[...]` constructor.
/// `mask[k]` corresponds to `$(k+1)`; positions past the param range
/// (`k >= mask.len`) are ignored. Returns true if any position was marked.
///
/// A parameter only needs a declared type OID when it sits inside an
/// `ARRAY[...]` constructor — that is the ONLY shape where PostgreSQL resolves
/// an unknown param to `text` (via the array element type) before the outer
/// comparison can supply the column's type, yielding `integer = text`. Params
/// ANYWHERE ELSE — including a `$N` on a text column in the SAME query that
/// merely also contains an unrelated `ARRAY[...]` literal — keep their
/// historical unknown type so their text→target coercion is preserved.
///
/// String literals (`'...'`, `''` escaping) and quoted identifiers (`"..."`)
/// are skipped, so an `ARRAY[` or `$1` appearing inside a literal is ignored.
fn markArrayParams(sql: []const u8, mask: []bool) bool {
    // One entry per currently-open '[' bracket: true if that bracket opened an
    // ARRAY[...] constructor. "Inside an array" == array_nesting > 0. Depth is
    // bounded; arrays realistically never nest past a handful of levels.
    // bounded: one flag per inline parameter, the same 64 the parameter buffers hold; the scan
    // below stops at that count.
    var bracket_is_array: [64]bool = undefined;
    var depth: usize = 0;
    var array_nesting: usize = 0; // count of true entries in bracket_is_array
    var array_pending = false; // the ARRAY keyword was just seen; next '[' opens a ctor
    var any = false;

    var i: usize = 0;
    while (i < sql.len) {
        const ch = sql[i];
        // Whitespace never clears a pending ARRAY keyword (`ARRAY  [` is valid).
        if (ch == ' ' or ch == '\t' or ch == '\n' or ch == '\r') {
            i += 1;
            continue;
        }
        switch (ch) {
            '\'' => {
                // single-quoted string literal ('' escapes an embedded quote)
                i += 1;
                while (i < sql.len) {
                    if (sql[i] == '\'') {
                        if (i + 1 < sql.len and sql[i + 1] == '\'') {
                            i += 2;
                            continue;
                        }
                        i += 1;
                        break;
                    }
                    i += 1;
                }
                array_pending = false;
            },
            '"' => {
                // double-quoted identifier ("" escapes an embedded quote)
                i += 1;
                while (i < sql.len) {
                    if (sql[i] == '"') {
                        if (i + 1 < sql.len and sql[i + 1] == '"') {
                            i += 2;
                            continue;
                        }
                        i += 1;
                        break;
                    }
                    i += 1;
                }
                array_pending = false;
            },
            '[' => {
                if (depth < bracket_is_array.len) {
                    bracket_is_array[depth] = array_pending;
                    if (array_pending) array_nesting += 1;
                }
                depth += 1;
                array_pending = false;
                i += 1;
            },
            ']' => {
                if (depth > 0) {
                    depth -= 1;
                    if (depth < bracket_is_array.len and bracket_is_array[depth]) {
                        array_nesting -= 1;
                    }
                }
                array_pending = false;
                i += 1;
            },
            '$' => {
                var j = i + 1;
                var n: usize = 0;
                var has_digit = false;
                while (j < sql.len and sql[j] >= '0' and sql[j] <= '9') {
                    n = n * 10 + (sql[j] - '0');
                    has_digit = true;
                    j += 1;
                }
                if (has_digit and array_nesting > 0 and n >= 1 and (n - 1) < mask.len) {
                    mask[n - 1] = true;
                    any = true;
                }
                array_pending = false;
                i = j;
            },
            else => {
                if (std.ascii.isAlphabetic(ch) or ch == '_') {
                    const start = i;
                    var j = i + 1;
                    while (j < sql.len and (std.ascii.isAlphanumeric(sql[j]) or sql[j] == '_')) j += 1;
                    // Case-insensitive "ARRAY" keyword arms the next '['.
                    array_pending = std.ascii.eqlIgnoreCase(sql[start..j], "ARRAY");
                    i = j;
                } else {
                    array_pending = false;
                    i += 1;
                }
            },
        }
    }
    return any;
}

/// Infer per-param Parse-time type OIDs from the Python values, but ONLY for
/// the params that sit lexically inside an `ARRAY[...]` constructor (see
/// markArrayParams) — every other position keeps the historical
/// zero-declaration Parse (0 in the returned slice). Returns ``.oids == null``
/// when nothing needs declaring; otherwise a slice of ``count`` OIDs.
fn computeParamOids(sql: []const u8, params_obj: ?*c.PyObject, stack_buf: []i32, jsonb_positions: []const usize) ParamOids {
    var out = ParamOids{};
    const plist = params_obj orelse return out;
    const size = c.PySequence_Size(plist);
    if (size <= 0) return out;
    // bounded: the line above returns for size <= 0, so this is a positive
    // Py_ssize_t, which a usize holds on every target this builds for.
    const count: usize = @intCast(size);

    // Mask of which param positions are inside an ARRAY[...] constructor.
    // bounded: one flag per inline parameter; a longer list takes the heap allocation beside
    // it, sized from the list.
    var mask_stack: [64]bool = @splat(false);
    var mask: []bool = mask_stack[0..];
    var mask_heap: ?[]bool = null;
    defer if (mask_heap) |m| allocator.free(m);
    if (count > mask_stack.len) {
        mask_heap = allocator.alloc(bool, count) catch return out; // OOM → historical path
        @memset(mask_heap.?, false);
        mask = mask_heap.?;
    }
    const any_array = markArrayParams(sql, mask[0..count]);
    // Nothing inside ARRAY[] and no Jsonb: untouched.
    if (!any_array and jsonb_positions.len == 0) return out;

    var buf: []i32 = stack_buf;
    if (count > stack_buf.len) {
        buf = allocator.alloc(i32, count) catch return out; // OOM → historical path
        out.heap = buf;
    }

    var any = false;
    var next_jsonb: usize = 0;
    for (0..count) |i| {
        // A Jsonb is jsonb wherever it stands.
        if (next_jsonb < jsonb_positions.len and jsonb_positions[next_jsonb] == i) {
            next_jsonb += 1;
            buf[i] = PG_OID_JSONB;
            any = true;
            continue;
        }
        // Only params inside an ARRAY[...] get a declared type; the rest stay 0.
        if (!mask[i]) {
            buf[i] = 0;
            continue;
        }
        // checked: the loop index is below the parameter count, which came from PySequence_Size and
        // is already a Py_ssize_t.
        const item = c.PySequence_GetItem(plist, @intCast(i)) orelse {
            buf[i] = 0;
            continue;
        };
        defer c.Py_DecRef(item);
        // Bool MUST be checked before Long — Python bool is an int subclass.
        if (c.PyBool_Check(item) != 0) {
            buf[i] = PG_OID_BOOL;
            any = true;
        } else if (c.PyLong_Check(item) != 0) {
            buf[i] = PG_OID_INT8;
            any = true;
        } else if (c.PyFloat_Check(item) != 0) {
            buf[i] = PG_OID_FLOAT8;
            any = true;
        } else {
            buf[i] = 0; // str/None/bytes/dict/list/Decimal/datetime → PG infers
        }
    }

    if (!any) {
        // No concrete OID needed — preserve the exact historical Parse bytes.
        if (out.heap) |h| {
            allocator.free(h);
            out.heap = null;
        }
        return out; // .oids stays null
    }
    out.oids = buf[0..count];
    return out;
}

// Stack-first param extraction: 64 on stack, heap for more.
// Returns the param count. Caller must defer cleanup of heap_* if used.
const ParamBufs = struct {
    strs: []?[]const u8,
    num_bufs: [][64]u8,
    count: usize,
    heap_strs: ?[]?[]const u8,
    heap_num: ?[][64]u8,
    /// Sequence parameters published to the bind layer; see `SequenceParams`.
    sequences: SequenceParams = .{},
    /// Where a `Jsonb` was bound; see `JsonbParams`.
    jsonb: JsonbParams = .{},

    fn deinit(self: *ParamBufs) void {
        self.sequences.deinit();
        self.jsonb.deinit();
        if (self.heap_strs) |h| allocator.free(h);
        if (self.heap_num) |h| allocator.free(h);
    }
};

// bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to the
// overflow buffer and then to the heap, both sized from the input - nothing is written past
// this.
fn initParamBufs(params_obj: ?*c.PyObject, stack_strs: *[64]?[]const u8, stack_bufs: *[64][64]u8) ?ParamBufs {
    var result = ParamBufs{
        .strs = stack_strs,
        .num_bufs = stack_bufs,
        .count = 0,
        .heap_strs = null,
        .heap_num = null,
    };
    if (params_obj) |plist| {
        const size = c.PySequence_Size(plist);
        if (size < 0) return result; // Not a sequence
        // checked: the line above returns for a negative size, so the count is non-negative and a
        // Py_ssize_t converts exactly to a usize.
        const count: usize = @intCast(size);
        if (count > 64) {
            result.heap_strs = allocator.alloc(?[]const u8, count) catch {
                py.setError("OOM allocating param buffers for {d} params", .{count});
                return null;
            };
            result.heap_num = allocator.alloc([64]u8, count) catch {
                allocator.free(result.heap_strs.?);
                result.heap_strs = null;
                py.setError("OOM allocating param buffers for {d} params", .{count});
                return null;
            };
            result.strs = result.heap_strs.?;
            result.num_bufs = result.heap_num.?;
        }
        result.count = count;
    }
    return result;
}

// ── SQL builders (all pre-built at registration time, not per-request) ───────

fn isValidIdentifier(name: []const u8) bool {
    if (name.len == 0 or name.len > 64) return false;
    for (name, 0..) |ch, i| {
        if (i == 0) {
            if (!std.ascii.isAlphabetic(ch) and ch != '_') return false;
        } else {
            if (!std.ascii.isAlphanumeric(ch) and ch != '_') return false;
        }
    }
    return true;
}

fn buildSelectOneSql(table: []const u8, pk_column: []const u8) ![]const u8 {
    return allocator.print("SELECT * FROM {s} WHERE {s} = $1", .{ table, pk_column });
}

fn buildSelectListSql(table: []const u8) ![]const u8 {
    return allocator.print("SELECT * FROM {s} LIMIT $1 OFFSET $2", .{table});
}

fn buildInsertSql(table: []const u8, columns: []const []const u8) ![]const u8 {
    // INSERT INTO users (name, email, age) VALUES ($1, $2, $3) RETURNING *
    // Uses heap buffers — registration-time only, no fixed buffer limits
    var col_list: std.ArrayList(u8) = .empty;
    defer col_list.deinit(allocator);
    var val_list: std.ArrayList(u8) = .empty;
    defer val_list.deinit(allocator);

    for (columns, 0..) |col, i| {
        if (i > 0) {
            try col_list.appendSlice(allocator, ", ");
            try val_list.appendSlice(allocator, ", ");
        }
        try col_list.appendSlice(allocator, col);
        {
            // bounded: a placeholder is a dollar sign and a decimal index; sixteen bytes covers
            // any index a statement can have, and bufPrint refuses rather than writing a
            // partial one.
            var param_buf: [16]u8 = undefined;
            // bounded: a dollar sign and a decimal index; bufPrint refuses rather than overruns
            // and the error abandons the registration.
            const param_str = try std.mem.print(&param_buf, "${d}", .{i + 1});
            try val_list.appendSlice(allocator, param_str);
        }
    }

    return allocator.print("INSERT INTO {s} ({s}) VALUES ({s}) RETURNING *", .{
        table,
        col_list.items,
        val_list.items,
    });
}

fn buildDeleteSql(table: []const u8, pk_column: []const u8) ![]const u8 {
    return allocator.print("DELETE FROM {s} WHERE {s} = $1", .{ table, pk_column });
}

/// Duplicate a comma-separated list into an owned array of owned, trimmed
/// strings. Either the whole list is built or nothing is: a failure part-way
/// gives back the strings already duplicated before it returns.
fn dupeCommaList(list: []const u8) ![]const []const u8 {
    if (list.len == 0) return try allocator.alloc([]const u8, 0);

    var count_iter = std.mem.splitScalar(u8, list, ',');
    var total: usize = 0;
    while (count_iter.next()) |_| total += 1;

    const out = try allocator.alloc([]const u8, total);
    var filled: usize = 0;
    errdefer {
        for (out[0..filled]) |s| allocator.free(s);
        allocator.free(out);
    }

    var iter = std.mem.splitScalar(u8, list, ',');
    while (iter.next()) |item| {
        out[filled] = try allocator.dupe(u8, std.mem.trim(u8, item, " "));
        filled += 1;
    }
    return out;
}

/// Build a fully owned db route entry, or build nothing at all.
///
/// Every string and every array in the result belongs to the entry, and
/// `DbRouteEntry.deinit` is the one place that gives them back. Each step takes
/// an errdefer, so an allocation failure half-way through unwinds the steps
/// before it rather than stranding them — which is what the old inline
/// `catch return null` chain did at each of its ten allocation points.
///
/// Each SQL string is the OP's: `select_one` gets the primary-key SELECT,
/// `select_list` the LIMIT/OFFSET one, `insert` the INSERT, `delete` the
/// DELETE, and every other slot is empty. The choice used to follow whether a
/// primary-key column was given, so a `select_list` route registered with one
/// (the Python default) held the single-row SELECT and bound its limit and
/// offset to `$1` — every request failed. `routeShapeError` has refused the
/// arguments no op can be served from before this runs.
fn buildDbRouteEntry(
    op: DbOp,
    method_s: []const u8,
    path_s: []const u8,
    table_s: []const u8,
    pk_col_s: []const u8,
    pk_param_s: []const u8,
    columns_s: []const u8,
    pool_handle: i64,
) !DbRouteEntry {
    const is_custom = op == .custom_query or op == .custom_query_single;

    const columns = try dupeCommaList(columns_s);
    errdefer {
        for (columns) |col| allocator.free(col);
        allocator.free(columns);
    }

    const pk_column: ?[]const u8 = if (pk_col_s.len > 0) try allocator.dupe(u8, pk_col_s) else null;
    errdefer if (pk_column) |v| allocator.free(v);

    const pk_param: ?[]const u8 = if (pk_param_s.len > 0) try allocator.dupe(u8, pk_param_s) else null;
    errdefer if (pk_param) |v| allocator.free(v);

    const table = try allocator.dupe(u8, table_s);
    errdefer allocator.free(table);

    // A custom query carries its SQL in the table argument and its parameter
    // names in the pk-column argument; the CRUD ops use both for what they say.
    const custom_sql: []const u8 = if (is_custom) try allocator.dupe(u8, table_s) else "";
    errdefer allocator.free(custom_sql);

    const param_names = try dupeCommaList(if (is_custom) pk_col_s else "");
    errdefer {
        for (param_names) |pn| allocator.free(pn);
        allocator.free(param_names);
    }

    // Prepared-statement cache name — repeat queries on this route skip Parse.
    // bounded: the name is built with allocPrint, sized from its pieces, so nothing is written
    // into a fixed buffer; null means this route's statements are not cached, which is a slower
    // route rather than a wrong one.
    const cache_name = allocator.print("db_{s}_{s}", .{ method_s, path_s }) catch null;
    errdefer if (cache_name) |v| allocator.free(v);

    const select_sql: []const u8 = switch (op) {
        .select_one => try buildSelectOneSql(table, pk_column orelse return error.MissingPkColumn),
        .select_list => try buildSelectListSql(table),
        else => "",
    };
    errdefer allocator.free(select_sql);

    const insert_sql: []const u8 = if (op == .insert) try buildInsertSql(table, columns) else "";
    errdefer allocator.free(insert_sql);

    const delete_sql: []const u8 = if (op == .delete)
        try buildDeleteSql(table, pk_column orelse return error.MissingPkColumn)
    else
        "";

    return .{
        .op = op,
        .pool_handle = pool_handle,
        .table = table,
        .columns = columns,
        .pk_column = pk_column,
        .pk_param = pk_param,
        .select_sql = select_sql,
        .insert_sql = insert_sql,
        .delete_sql = delete_sql,
        .custom_sql = custom_sql,
        .param_names = param_names,
        .cache_name = cache_name,
        .schema = null,
    };
}
// ── JSON serialization — delegates to pg.zig's writeJsonRow ──────────────────

/// Serialize a row to JSON. Tries the caller's stack buffer first, then grows
/// via heap. The caller frees `heap_buf` when it is non-null.
///
/// Three outcomes, which the auto-CRUD routes answer differently: the row's
/// JSON; `malformed_col` set — a column whose wire bytes are not a value of its
/// type, which fails the request the way the object path fails the query
/// (never a `null` or `[]` that reads as a value the server sent); or neither,
/// with `json` empty — a row the growth factors below could not fit.
const SerResult = struct { json: []const u8, heap_buf: ?[]u8, malformed_col: ?usize = null };

fn serializeRowAlloc(row: anytype, col_names: []const []const u8, stack_buf: []u8) SerResult {
    var malformed_col: usize = 0;
    if (row.writeJsonRow(col_names, stack_buf, &malformed_col)) |len| {
        return .{ .json = stack_buf[0..len], .heap_buf = null };
    } else |err| switch (err) {
        error.Malformed => return .{ .json = "", .heap_buf = null, .malformed_col = malformed_col },
        error.NoSpace => {},
    }
    // Stack buffer too small — compute needed size from actual row data.
    // Sum raw data + column names + JSON structural overhead (quotes, colons, commas).
    var raw_size: usize = 2; // {}
    const ncols = @min(col_names.len, row.values.len);
    for (0..ncols) |i| {
        raw_size += col_names[i].len + 4; // "name":,
        if (!row.values[i].is_null) {
            raw_size += row.values[i].data.len;
        }
        raw_size += 8; // overhead per column (quotes, null literal, etc.)
    }
    // Try 2x first (handles typical text), then 6x (handles pathological escaping)
    // bounded: the two growth factors tried in order, written out at compile time.
    const multipliers = [_]usize{ 2, 6 };
    for (multipliers) |mult| {
        const needed = raw_size * mult;
        const heap = allocator.alloc(u8, needed) catch continue;
        if (row.writeJsonRow(col_names, heap, &malformed_col)) |len| {
            return .{ .json = heap[0..len], .heap_buf = heap };
        } else |err| {
            allocator.free(heap);
            if (err == error.Malformed) return .{ .json = "", .heap_buf = null, .malformed_col = malformed_col };
        }
    }
    return .{ .json = "", .heap_buf = null };
}

/// Answer an auto-CRUD request whose row could not be serialized: a column the
/// driver cannot render is a decode failure — tallied on the same counter the
/// object path's failures are, and a 500 naming the column's position and
/// type — and a row too large for the serializer's growth is the 500 it always
/// was. The column's NAME stays out of a response body.
fn sendSerializeFailure(stream: py.NetStream, ser: SerResult, oids: []const i32, sendErrorFn: ErrorWriter) void {
    const ci = ser.malformed_col orelse {
        sendErrorFn(stream, 500, "Row too large to serialize");
        return;
    };
    noteDecodeFailure();
    // bounded: a fixed message shape around two integers; bufPrint refuses rather than
    // writing a partial message, and the refusal falls back to the shape without them.
    var buf: [128]u8 = undefined;
    const detail = std.mem.print(
        &buf,
        "Failed to decode result column {d} of PostgreSQL type OID {d}",
        .{ ci, columnOid(oids, ci) },
    ) catch "Failed to decode a result column";
    sendErrorFn(stream, 500, detail);
}
// ── Request dispatch (called from server.zig fast-exit path) ─────────────────

/// The 4xx/5xx writer an auto-CRUD dispatch is handed.
///
/// Separate from the body writer because an error answer is not a body this
/// route composes — it is the platform's unified `{"detail","status"}` shape,
/// rendered by the one native error writer, so a client parses a failure from
/// an auto-CRUD path exactly as it parses one from anywhere else in the
/// server. A plain fn pointer for the same reason the body writer is one: the
/// caller splices per-request policy headers this route knows nothing about.
pub const ErrorWriter = *const fn (py.NetStream, u16, []const u8) void;

/// The largest JSON array an auto-CRUD list route answers.
///
/// A list route's page size is the request's own `limit`, so the body it
/// assembles has no size this process chose. It used to be a fixed 64 KB
/// buffer, and the row loop stopped at the first row that did not fit and
/// answered what it had: a 200 carrying a well-formed array SHORTER than the
/// page asked for, cached under the page's key so every later request got the
/// same short page. The body now grows with the rows up to this ceiling, and a
/// page past it is refused whole.
// bounded: AUTO_CRUD_LIST_MAX_BYTES — a stated ceiling on one response body; past it
// the route answers 500 and caches nothing.
const AUTO_CRUD_LIST_MAX_BYTES: usize = 32 * 1024 * 1024;

/// Render every row of `result` as the JSON array a list route answers, into
/// `out`. False means the request has been answered with the unified error body
/// already — a row that could not be read or serialized, or a page past
/// AUTO_CRUD_LIST_MAX_BYTES — and nothing may be sent or cached.
fn renderListBody(
    result: *pg.Result,
    stream: py.NetStream,
    sendErrorFn: ErrorWriter,
    out: *std.ArrayList(u8),
) bool {
    out.ensureTotalCapacity(allocator, 4096) catch {
        sendErrorFn(stream, 500, "Out of memory");
        return false;
    };
    out.appendAssumeCapacity('[');
    var row_count: usize = 0;
    while (true) {
        // Mid-stream failure — a 500, never a 200 carrying the rows that
        // happened to arrive before the wire broke. The body is assembled here
        // and sent once at the end, so nothing has been written yet and the
        // refusal is a complete answer. The partial body is never cached.
        const row = result.next() catch |err| {
            sendNamedQueryError(stream, err, sendErrorFn);
            return false;
        } orelse break;
        // bounded: the first 8 KB of the serialised rows; the serialiser grows to a
        // heap buffer sized from the result when it needs more, which is what the
        // heap_buf beside it holds.
        var row_stack: [8192]u8 = undefined;
        const row_ser = serializeRowAlloc(row, result.column_names, &row_stack);
        defer if (row_ser.heap_buf) |h| allocator.free(h);
        // A row that cannot be serialized fails the request: stopping here
        // answered 200 with the rows before it, and cached that.
        if (row_ser.json.len == 0) {
            sendSerializeFailure(stream, row_ser, row.oids, sendErrorFn);
            return false;
        }
        // The separator, the row and the closing bracket must all fit under
        // the ceiling; a page that does not is refused whole, never cut short.
        if (out.items.len + row_ser.json.len + 2 > AUTO_CRUD_LIST_MAX_BYTES) {
            sendErrorFn(stream, 500, "Result too large to answer");
            return false;
        }
        const appended = blk: {
            if (row_count > 0) out.append(allocator, ',') catch break :blk false;
            out.appendSlice(allocator, row_ser.json) catch break :blk false;
            break :blk true;
        };
        if (!appended) {
            sendErrorFn(stream, 500, "Out of memory");
            return false;
        }
        row_count += 1;
    }
    out.append(allocator, ']') catch {
        sendErrorFn(stream, 500, "Out of memory");
        return false;
    };
    return true;
}

/// A query 500 that names the error it is reporting.
///
/// A bare "Query failed" fired on exactly one CI platform and had nothing to
/// say for itself — the code HAD the error name and threw it away, which
/// turned a diagnosis into cross-platform archaeology. The name is a Zig error
/// tag, not user data, so it leaks nothing.
fn sendNamedQueryError(
    stream: py.NetStream,
    err: anyerror,
    sendErrorFn: ErrorWriter,
) void {
    // bounded: a fixed error shape plus a bounded name; bufPrint refuses rather than writing a
    // partial message.
    var buf: [160]u8 = undefined;
    const detail = std.mem.print(
        &buf,
        "Query failed: {s}",
        .{@errorName(err)},
    ) catch "Query failed";
    sendErrorFn(stream, 500, detail);
}

/// A path parameter as the text its caller sent: the URL segment
/// percent-decoded, with `+` kept literal (a path uses `+` as itself).
///
/// Every Python route receives its path parameters decoded
/// (`percentDecodePathValue` in server.zig); the auto-CRUD routes bound the raw
/// segment, so a text key `a b` requested as `/items/a%20b` was looked up as
/// the five characters `a%20b` and answered 404 for a row that exists. `owned`
/// is the heap copy when decoding was needed; a segment with no `%` is used as
/// it is and allocates nothing.
const PathText = struct {
    text: []const u8,
    owned: ?[]u8 = null,

    fn deinit(self: PathText) void {
        if (self.owned) |o| allocator.free(o);
    }
};

/// Decode one path segment, or null when there is no memory to decode it into.
fn decodePathText(raw: []const u8) ?PathText {
    if (std.mem.findScalar(u8, raw, '%') == null) return .{ .text = raw };
    const buf = allocator.alloc(u8, raw.len) catch return null;
    // checked: decoding never lengthens, so a buffer of the raw length holds
    // all of it and percentDecode never truncates here.
    return .{ .text = server.percentDecode(raw, buf, false), .owned = buf };
}

/// Did the server refuse a statement because a parameter is not a value of
/// the type it was bound to — SQLSTATE class 22, data exception?
///
/// A row route binds exactly one parameter, the key from the path, as text
/// that the key column's own input function reads: `abc` for an integer key,
/// `2147483648` for an int4 key, a NUL or invalid UTF-8 for a text key. No row
/// can have such a key, so the route answers 404 — the answer for a key that
/// names nothing — instead of the 500 that reported the caller's URL as a
/// server fault. Read before anything else touches the connection: the error
/// fields point into the reader's buffer.
fn keyRefusedByType(conn: *pg.Conn, err: anyerror) bool {
    if (err != error.PG) return false;
    const pg_err = conn.err orelse return false;
    return std.mem.startsWith(u8, pg_err.code, "22");
}

/// The page a list route was asked for: `limit` and `offset` from the query
/// string, each non-negative decimal digits that fit a bigint.
const ListPage = struct {
    limit: u63 = 50,
    offset: u63 = 0,
};

/// Parse `limit` / `offset` out of a query string, or null when either is
/// present and is not a non-negative integer.
///
/// The names are compared decoded and WHOLE: the old scan took any pair that
/// merely contained `limit=`, so `?xlimit=5` set the limit and `?q=limit=9` did
/// too. The values are decoded and must be digits only; the old scan bound the
/// raw text and a value PostgreSQL could not read (`abc`, `-1`) came back as a
/// 500 naming the server. A malformed page is the caller's to fix: 400.
fn parseListPage(query_string: []const u8) ?ListPage {
    var page: ListPage = .{};
    if (query_string.len == 0) return page;
    var it = std.mem.splitScalar(u8, query_string, '&');
    while (it.next()) |pair| {
        const eq = std.mem.findScalar(u8, pair, '=') orelse continue;
        const name = pair[0..eq];
        const is_limit = server.decodedEquals(name, "limit", true);
        if (!is_limit and !server.decodedEquals(name, "offset", true)) continue;
        const raw = pair[eq + 1 ..];
        // bounded: LIST_PAGE_VALUE_MAX — a value longer than this cannot decode
        // to the at most nineteen digits of a bigint without leading zeros
        // PostgreSQL would also have to read; it is refused, never cut.
        var buf: [LIST_PAGE_VALUE_MAX]u8 = undefined;
        if (raw.len > buf.len) return null;
        const digits = server.percentDecode(raw, &buf, true);
        if (digits.len == 0) return null;
        for (digits) |ch| if (ch < '0' or ch > '9') return null;
        const n = std.fmt.parseInt(u63, digits, 10) catch return null;
        if (is_limit) page.limit = n else page.offset = n;
    }
    return page;
}

// bounded: LIST_PAGE_VALUE_MAX — three encoded bytes for each of a bigint's
// nineteen digits, plus room for a few leading zeros.
const LIST_PAGE_VALUE_MAX: usize = 64;

pub fn handleDbRoute(
    stream: py.NetStream,
    entry: *const DbRouteEntry,
    body: []const u8,
    params: *const router_mod.RouteParams,
    query_string: []const u8,
    sendResponseFn: *const fn (py.NetStream, u16, []const u8, []const u8) void,
    sendErrorFn: ErrorWriter,
) void {
    switch (entry.op) {
        .select_one => {
            const pk_param = entry.pk_param orelse "id";
            const pk_raw = params.get(pk_param) orelse {
                sendErrorFn(stream, 400, "Missing primary key");
                return;
            };
            const pk_text = decodePathText(pk_raw) orelse {
                sendErrorFn(stream, 503, "Out of memory decoding the key");
                return;
            };
            defer pk_text.deinit();
            const pk_val = pk_text.text;

            // Cache check — build cache key from table + pk value.
            // The POOL is part of the key. Two routes can name the same table
            // on two databases — that is what `using=` is for — and a key of
            // table plus primary key would serve one route's row to the other.
            // bounded: the primary key arrives in the URL and has no length
            // this process chooses, so a key that does not fit is "" — which
            // every cacheGet and cachePut below treats as NOT CACHEABLE, and
            // the request is answered from the database. It must never be a
            // SHORTENED key: two primary keys agreeing on a prefix would then
            // be one entry, and one caller's row would be served to the other.
            var cache_key_buf: [256]u8 = undefined;
            // bounded: a key that does not fit is "", which every cacheGet and cachePut treats
            // as NOT CACHEABLE - the request is answered from the database. It must never be a
            // SHORTENED key: two different requests would then share one entry, and one
            // caller's rows would be served to the other.
            const cache_key = std.mem.print(&cache_key_buf, "GET:{d}:{s}:{s}", .{ entry.pool_handle, entry.table, pk_val }) catch "";
            if (cache_key.len > 0) {
                if (cacheGet(cache_key)) |cached_body| {
                    defer allocator.free(cached_body); // owned copy (F12)
                    sendResponseFn(stream, 200, "application/json", cached_body);
                    return;
                }
            }

            const acq = acquireConnByHandle(entry.pool_handle) orelse {
                sendErrorFn(stream, 503, "Database connection unavailable");
                return;
            };
            const conn = acq.conn;
            // Release ONLY a pool-owned connection; a pinned/thread-owned one is
            // still referenced elsewhere and releasing it would alias it (F3).
            defer releaseAcquired(acq);

            var result = conn.queryOpts(entry.select_sql, .{pk_val}, .{ .column_names = true, .cache_name = entry.cache_name }) catch |err| {
                if (keyRefusedByType(conn, err)) {
                    sendErrorFn(stream, 404, "Not found");
                    return;
                }
                // The ERROR NAME travels in the body. This 500 fired on one CI
                // platform with nothing to say for itself, which turned a
                // named error the code had in hand into a cross-platform
                // archaeology exercise; a route that fails must say why.
                sendNamedQueryError(stream, err, sendErrorFn);
                return;
            };
            // Not `result.deinit()`: the branch below sends the FIRST row and
            // stops, leaving the result's CommandComplete and ReadyForQuery
            // unread and the connection wedged in `.query` for whatever runs
            // next on this thread.
            defer finishResult(result, conn);

            // A read that FAILS is not a read that found nothing. `catch null`
            // made the two indistinguishable here, so a connection that broke
            // between Execute and the first DataRow was answered with the same
            // 404 as a primary key that does not exist.
            const first = result.next() catch |err| {
                sendNamedQueryError(stream, err, sendErrorFn);
                return;
            };
            if (first) |row| {
                // bounded: the first 8 KB of the serialised rows; the serialiser grows to a
                // heap buffer sized from the result when it needs more, which is what the
                // heap_buf beside it holds.
                var json_stack: [8192]u8 = undefined;
                const ser = serializeRowAlloc(row, result.column_names, &json_stack);
                defer if (ser.heap_buf) |h| allocator.free(h);
                if (ser.json.len == 0) {
                    sendSerializeFailure(stream, ser, row.oids, sendErrorFn);
                    return;
                }
                if (cache_key.len > 0) {
                    cachePut(cache_key, ser.json, entry.table);
                }
                sendResponseFn(stream, 200, "application/json", ser.json);
            } else {
                sendErrorFn(stream, 404, "Not found");
            }
        },

        .select_list => {
            const page = parseListPage(query_string) orelse {
                sendErrorFn(stream, 400, "limit and offset must be non-negative integers");
                return;
            };
            // The page as the digits bound to the statement: the parsed
            // numbers written back out, so `?limit=01` and `?limit=1` are one
            // page and one cache entry.
            // bounded: a u63 in decimal is at most nineteen digits; bufPrint of
            // one into a 24-byte buffer cannot fail.
            var limit_buf: [24]u8 = undefined;
            // bounded: as limit_buf.
            var offset_buf: [24]u8 = undefined;
            // bounded: a u63 in decimal is at most nineteen digits, inside the
            // 24 bytes of limit_buf, so bufPrint cannot run out of room.
            const limit = std.mem.print(&limit_buf, "{d}", .{page.limit}) catch unreachable;
            // bounded: as limit — nineteen digits at most, inside offset_buf.
            const offset = std.mem.print(&offset_buf, "{d}", .{page.offset}) catch unreachable;

            // Cache check for list queries.
            // bounded: the limit and offset are at most nineteen digits each and
            // the table name is the route's own, so a key that does not fit is
            // "" — not cacheable, answered from the database — rather than a
            // shortened key two different pages would share.
            var cache_key_buf: [256]u8 = undefined;
            // bounded: a key that does not fit is "", which every cacheGet and cachePut treats
            // as NOT CACHEABLE - the request is answered from the database. It must never be a
            // SHORTENED key: two different requests would then share one entry, and one
            // caller's rows would be served to the other.
            const cache_key = std.mem.print(&cache_key_buf, "LIST:{d}:{s}:{s}:{s}", .{ entry.pool_handle, entry.table, limit, offset }) catch "";
            if (cache_key.len > 0) {
                if (cacheGet(cache_key)) |cached_body| {
                    defer allocator.free(cached_body); // owned copy (F12)
                    sendResponseFn(stream, 200, "application/json", cached_body);
                    return;
                }
            }

            const acq = acquireConnByHandle(entry.pool_handle) orelse {
                sendErrorFn(stream, 503, "Database connection unavailable");
                return;
            };
            const conn = acq.conn;
            // Release ONLY a pool-owned connection; a pinned/thread-owned one is
            // still referenced elsewhere and releasing it would alias it (F3).
            defer releaseAcquired(acq);

            const result = conn.queryOpts(entry.select_sql, .{ limit, offset }, .{ .column_names = true, .cache_name = entry.cache_name }) catch |err| {
                sendNamedQueryError(stream, err, sendErrorFn);
                return;
            };
            // Not `result.deinit()`: the row loop below breaks as soon as the
            // response buffer is full, leaving unread rows and the trailing
            // ReadyForQuery on the wire — and so does the mid-stream error
            // path. This drains on every exit, that one included.
            defer finishResult(result, conn);

            var out: std.ArrayList(u8) = .empty;
            defer out.deinit(allocator);
            if (!renderListBody(result, stream, sendErrorFn, &out)) return;

            const response_body = out.items;
            if (cache_key.len > 0) {
                cachePut(cache_key, response_body, entry.table);
            }
            sendResponseFn(stream, 200, "application/json", response_body);
        },

        .insert => {
            if (body.len == 0) {
                sendErrorFn(stream, 400, "Request body required");
                return;
            }

            if (entry.schema) |schema| {
                const vr = dhi.validateJson(body, &schema);
                switch (vr) {
                    .ok => {},
                    .err => |ve| {
                        defer ve.deinit();
                        sendResponseFn(stream, ve.status_code, "application/json", ve.body);
                        return;
                    },
                }
            }

            const parsed = std.json.parseFromSlice(std.json.Value, allocator, body, .{}) catch {
                sendErrorFn(stream, 400, "Invalid JSON");
                return;
            };
            defer parsed.deinit();

            const obj = switch (parsed.value) {
                .object => |o| o,
                else => {
                    sendErrorFn(stream, 400, "Expected JSON object");
                    return;
                },
            };

            // Stack for <=64 columns, heap for more
            var stack_values: [64]?[]const u8 = undefined;
            const ncols = entry.columns.len;
            var heap_values: ?[]?[]const u8 = null;
            const values: []?[]const u8 = if (ncols <= 64)
                stack_values[0..ncols]
            else blk: {
                heap_values = allocator.alloc(?[]const u8, ncols) catch {
                    sendErrorFn(stream, 500, "Too many columns");
                    return;
                };
                break :blk heap_values.?;
            };
            defer if (heap_values) |h| allocator.free(h);

            // The text of each number is formatted into this request's arena
            // and given back with it. A number that could not be formatted
            // fails the request: binding "" in its place inserted a row the
            // caller never sent and answered 201 for it.
            var num_arena = std.heap.ArenaAllocator.init(allocator);
            defer num_arena.deinit();
            const num_alloc = num_arena.allocator();
            for (entry.columns[0..ncols], 0..) |col, i| {
                if (obj.get(col)) |val| {
                    values[i] = switch (val) {
                        .string => |s| s,
                        // A number past i64/f64 arrives as its own text.
                        .number_string => |s| s,
                        .integer => |n| num_alloc.print("{d}", .{n}) catch {
                            sendErrorFn(stream, 500, "Insert failed: out of memory");
                            return;
                        },
                        .float => |f| num_alloc.print("{d}", .{f}) catch {
                            sendErrorFn(stream, 500, "Insert failed: out of memory");
                            return;
                        },
                        .bool => |b| if (b) "true" else "false",
                        .null => null,
                        // An array or object has no one text form a column
                        // takes; binding "" for it stored a value never sent.
                        .array, .object => {
                            sendErrorFn(stream, 400, "Insert value must be a string, number, boolean or null");
                            return;
                        },
                    };
                } else {
                    values[i] = null;
                }
            }

            const acq = acquireConnByHandle(entry.pool_handle) orelse {
                sendErrorFn(stream, 503, "Database connection unavailable");
                return;
            };
            const conn = acq.conn;
            // Release ONLY a pool-owned connection; a pinned/thread-owned one is
            // still referenced elsewhere and releasing it would alias it (F3).
            defer releaseAcquired(acq);

            const insert_result = execWithParams(conn, entry.insert_sql, values[0..ncols], entry.cache_name, null);
            if (insert_result) |result| {
                // An INSERT ... RETURNING is a row-returning statement: the
                // branch below reads its one row and stops, so the drain is
                // the same requirement it is on a SELECT.
                defer finishResult(result, conn);
                // Invalidate cache on write
                invalidateTableCache(entry.table);
                // An INSERT whose RETURNING row could not be read is not an
                // INSERT with nothing to return: `catch null` reported the
                // broken read as 201 Created, which is the one answer a client
                // acts on irreversibly.
                const created = result.next() catch |err| {
                    sendNamedQueryError(stream, err, sendErrorFn);
                    return;
                };
                if (created) |row| {
                    // bounded: the first 8 KB of the serialised rows; the serialiser grows to a
                    // heap buffer sized from the result when it needs more, which is what the
                    // heap_buf beside it holds.
                    var json_stack2: [8192]u8 = undefined;
                    const ser2 = serializeRowAlloc(row, result.column_names, &json_stack2);
                    defer if (ser2.heap_buf) |h| allocator.free(h);
                    if (ser2.json.len == 0) {
                        // The row IS inserted, so the answer stays 201 — a 500
                        // would invite the retry that inserts it twice. Only its
                        // echo is withheld, and a malformed column is tallied.
                        if (ser2.malformed_col != null) noteDecodeFailure();
                        sendResponseFn(stream, 201, "application/json", "{\"created\": true}");
                        return;
                    }
                    sendResponseFn(stream, 201, "application/json", ser2.json);
                } else {
                    sendResponseFn(stream, 201, "application/json", "{\"created\": true}");
                }
            } else {
                sendErrorFn(stream, 500, "Insert failed");
            }
        },

        .delete => {
            const pk_param = entry.pk_param orelse "id";
            const pk_raw = params.get(pk_param) orelse {
                sendErrorFn(stream, 400, "Missing primary key");
                return;
            };
            const pk_text = decodePathText(pk_raw) orelse {
                sendErrorFn(stream, 503, "Out of memory decoding the key");
                return;
            };
            defer pk_text.deinit();
            const pk_val = pk_text.text;

            const acq = acquireConnByHandle(entry.pool_handle) orelse {
                sendErrorFn(stream, 503, "Database connection unavailable");
                return;
            };
            const conn = acq.conn;
            // Release ONLY a pool-owned connection; a pinned/thread-owned one is
            // still referenced elsewhere and releasing it would alias it (F3).
            defer releaseAcquired(acq);

            const affected = conn.exec(entry.delete_sql, .{pk_val}) catch |err| {
                // A key its column cannot hold deletes nothing: 404, as for a
                // key that names no row.
                if (keyRefusedByType(conn, err)) {
                    sendErrorFn(stream, 404, "Not found");
                    return;
                }
                sendErrorFn(stream, 500, "Delete failed");
                return;
            };

            // Invalidate cache on write
            invalidateTableCache(entry.table);

            if (affected) |n| {
                if (n > 0) {
                    sendResponseFn(stream, 204, "application/json", "");
                } else {
                    sendErrorFn(stream, 404, "Not found");
                }
            } else {
                sendErrorFn(stream, 404, "Not found");
            }
        },

        .custom_query, .custom_query_single => {
            // Collect params: path params first, then query string params.
            // bounded: sixteen values, the most this route shape binds; the
            // loop below stops at that count.
            var param_values: [16]?[]const u8 = undefined;
            var param_count: usize = 0;

            // A query string is percent-encoded and this responder used to
            // compare and bind it RAW: `?since=2024-01-01T00%3A00%3A00` never
            // matched a name containing a reserved character, and when a name
            // did match, the twenty-nine characters `2024-01-01T00%3A00%3A00`
            // were bound to the statement instead of the twenty the caller
            // sent. Every other dispatch path in this process decodes first;
            // this one now uses the same decoder.
            //
            // Decoding never lengthens a string, so ONE buffer the size of the
            // whole query string holds every decoded value at once. Each
            // matched value is bump-allocated out of it and lives until the
            // response is sent, which is what the cache key and the bind both
            // need. Names are compared without a buffer at all.
            const decode_pool: []u8 = if (query_string.len > 0)
                allocator.alloc(u8, query_string.len) catch {
                    sendErrorFn(stream, 503, "Out of memory decoding query parameters");
                    return;
                }
            else
                &.{};
            defer if (decode_pool.len > 0) allocator.free(decode_pool);
            var decode_used: usize = 0;

            // Path values are decoded the same way (without `+` → space, which
            // is a query-string convention): a Python route receives
            // `/by/a%20b` as `a b`, and this route bound `a%20b`. One buffer
            // the size of every path value the loop below binds holds each
            // decoded one.
            var path_total: usize = 0;
            for (entry.param_names[0..@min(entry.param_names.len, 16)]) |pname| {
                if (params.get(pname)) |v| path_total += v.len;
            }
            const path_pool: []u8 = if (path_total > 0)
                allocator.alloc(u8, path_total) catch {
                    sendErrorFn(stream, 503, "Out of memory decoding path parameters");
                    return;
                }
            else
                &.{};
            defer if (path_pool.len > 0) allocator.free(path_pool);
            var path_used: usize = 0;

            // A query string this route reads must be text, judged as
            // Request.query_params judges it: a name or value that decodes to
            // bytes that are not UTF-8 is the client's 400 — never bound, where
            // PostgreSQL refused it and the client was told 500.
            const reads_query = for (entry.param_names[0..@min(entry.param_names.len, 16)]) |pname| {
                if (params.get(pname) == null) break true;
            } else false;
            if (reads_query and query_string.len > 0) {
                if (server.queryNonUtf8Refusal(query_string, decode_pool)) |detail| {
                    sendErrorFn(stream, 400, detail);
                    return;
                }
            }

            for (entry.param_names) |pname| {
                if (param_count >= 16) break;
                if (params.get(pname)) |v| {
                    // checked: decoding only shortens, and the pool is the sum
                    // of the lengths of exactly the values this loop binds.
                    const decoded = server.percentDecode(v, path_pool[path_used..], false);
                    // A segment that is not UTF-8 text names no row: the
                    // unified 404 an unparsable typed segment gets, never a
                    // bind PostgreSQL refuses (a 500).
                    if (!std.unicode.utf8ValidateSlice(decoded)) {
                        sendErrorFn(stream, 404, "Not Found");
                        return;
                    }
                    path_used += decoded.len;
                    param_values[param_count] = decoded;
                    param_count += 1;
                } else {
                    // Try query string
                    var found = false;
                    if (query_string.len > 0) {
                        var qs_iter = std.mem.splitScalar(u8, query_string, '&');
                        while (qs_iter.next()) |pair| {
                            const eq = std.mem.find(u8, pair, "=") orelse continue;
                            if (server.decodedEquals(pair[0..eq], pname, true)) {
                                const raw = pair[eq + 1 ..];
                                // checked: decoding only ever shortens, and the
                                // pool is the length of the whole query string,
                                // of which every raw value is a disjoint part —
                                // so the remaining space always covers this one.
                                const decoded = server.percentDecode(
                                    raw,
                                    decode_pool[decode_used..],
                                    true,
                                );
                                decode_used += decoded.len;
                                param_values[param_count] = decoded;
                                param_count += 1;
                                found = true;
                                break;
                            }
                        }
                    }
                    if (!found) {
                        param_values[param_count] = "";
                        param_count += 1;
                    }
                }
            }

            // Cache check. The POOL leads the key: the same SQL against two
            // databases is two different answers, and a key of SQL plus
            // parameters would serve one route's rows to the other.
            // bounded: every append goes through the Builder, which refuses at
            // 4096 rather than writing a prefix, so the key is complete or the
            // request is not cacheable.
            var cache_key_buf: [4096]u8 = undefined;
            var ckb = py.bounds.Builder.init(&cache_key_buf);
            const cache_key = buildCustomQueryCacheKey(
                &ckb,
                entry.pool_handle,
                entry.custom_sql,
                param_values[0..param_count],
            );

            if (db_cache_enabled and cache_key.len > 0) {
                if (cacheGet(cache_key)) |cached_body| {
                    defer allocator.free(cached_body); // owned copy (F12)
                    sendResponseFn(stream, 200, "application/json", cached_body);
                    return;
                }
            }

            const acq = acquireConnByHandle(entry.pool_handle) orelse {
                sendErrorFn(stream, 503, "Database connection unavailable");
                return;
            };
            const conn = acq.conn;
            // Release ONLY a pool-owned connection; a pinned/thread-owned one is
            // still referenced elsewhere and releasing it would alias it (F3).
            defer releaseAcquired(acq);

            const result_opt = execWithParams(conn, entry.custom_sql, param_values[0..param_count], entry.cache_name, null);
            if (result_opt) |result| {
                // Both branches below can stop reading early — the single-row
                // one always does, the array one when its buffer fills — so
                // the drain is unconditional here too.
                defer finishResult(result, conn);

                if (entry.op == .custom_query_single) {
                    // Single row — a failed read is a 500, not the 404 that
                    // `catch null` turned it into.
                    const only = result.next() catch |err| {
                        sendNamedQueryError(stream, err, sendErrorFn);
                        return;
                    };
                    if (only) |row| {
                        // bounded: the first 8 KB of the serialised rows; the serialiser grows
                        // to a heap buffer sized from the result when it needs more, which is
                        // what the heap_buf beside it holds.
                        var json_stack3: [8192]u8 = undefined;
                        const ser3 = serializeRowAlloc(row, result.column_names, &json_stack3);
                        defer if (ser3.heap_buf) |h| allocator.free(h);
                        if (ser3.json.len == 0) {
                            sendSerializeFailure(stream, ser3, row.oids, sendErrorFn);
                            return;
                        }
                        if (cache_key.len > 0) cachePut(cache_key, ser3.json, entry.table);
                        sendResponseFn(stream, 200, "application/json", ser3.json);
                    } else {
                        sendErrorFn(stream, 404, "Not found");
                    }
                } else {
                    // Multi-row — JSON array
                    var out: std.ArrayList(u8) = .empty;
                    defer out.deinit(allocator);
                    if (!renderListBody(result, stream, sendErrorFn, &out)) return;

                    const resp = out.items;
                    if (cache_key.len > 0) cachePut(cache_key, resp, entry.table);
                    sendResponseFn(stream, 200, "application/json", resp);
                }
            } else {
                sendErrorFn(stream, 500, "Query failed");
            }
        },
    }
}
fn execWithParams(conn: *pg.Conn, sql: []const u8, values: []const ?[]const u8, cache_name: ?[]const u8, param_oids: ?[]const i32) ?*pg.Result {
    const opts = pg.Conn.QueryOpts{ .column_names = true, .cache_name = cache_name, .param_oids = param_oids };
    // Fast path: 0-8 params use compile-time tuples (no overhead)
    // Each value is ?[]const u8 — null = SQL NULL, non-null = text param
    return switch (values.len) {
        0 => conn.queryOpts(sql, .{}, opts) catch |e| return noteExecError(e),
        1 => conn.queryOpts(sql, .{values[0]}, opts) catch |e| return noteExecError(e),
        2 => conn.queryOpts(sql, .{ values[0], values[1] }, opts) catch |e| return noteExecError(e),
        3 => conn.queryOpts(sql, .{ values[0], values[1], values[2] }, opts) catch |e| return noteExecError(e),
        4 => conn.queryOpts(sql, .{ values[0], values[1], values[2], values[3] }, opts) catch |e| return noteExecError(e),
        5 => conn.queryOpts(sql, .{ values[0], values[1], values[2], values[3], values[4] }, opts) catch |e| return noteExecError(e),
        6 => conn.queryOpts(sql, .{ values[0], values[1], values[2], values[3], values[4], values[5] }, opts) catch |e| return noteExecError(e),
        7 => conn.queryOpts(sql, .{ values[0], values[1], values[2], values[3], values[4], values[5], values[6] }, opts) catch |e| return noteExecError(e),
        8 => conn.queryOpts(sql, .{ values[0], values[1], values[2], values[3], values[4], values[5], values[6], values[7] }, opts) catch |e| return noteExecError(e),
        // Slow path: 9+ params use Stmt API with runtime bind loop
        else => execWithParamsDynamic(conn, sql, values, opts),
    };
}

/// Execute a query with >8 parameters using pg.zig's Stmt API directly.
/// Uses runtime bind loop instead of compile-time tuple expansion.
/// Respects the per-connection prepared statement cache (cache_name in opts).
fn execWithParamsDynamic(conn: *pg.Conn, sql: []const u8, values: []const ?[]const u8, opts: pg.Conn.QueryOpts) ?*pg.Result {
    const name = opts.cache_name;
    pg.types.clearBindFailure();

    // Check per-connection prepared statement cache — after dropping it if the
    // session's client encoding changed, as queryOpts does.
    conn.stmtCacheSyncEncoding();
    if (name) |n| {
        if (conn._prepared_statements.getPtr(n)) |describe| {
            // CACHE HIT: skip PARSE, use cached statement metadata
            trace("execWithParamsDynamic: CACHE HIT name={s} conn={x}", .{ n, @intFromPtr(conn) });
            var stmt = pg.Stmt.fromDescribe(conn, describe, opts) catch |e| return noteExecError(e);
            errdefer stmt.deinit();

            conn.stmtCacheMoveToEnd(n);

            // stmt.deinit() runs endFlow() + frees stmt's arena on every failure,
            // so a mid-flow pooled connection is not returned to the pool desynced
            // (the errdefer above never fires — this fn returns ?*Result, not !).
            conn._reader.startFlow(stmt.arena.allocator(), opts.timeout) catch |e| {
                _ = noteExecError(e);
                stmt.deinit();
                return null;
            };
            conn.write(&.{ 'S', 0, 0, 0, 4 }) catch |e| {
                _ = noteExecError(e);
                stmt.deinit();
                return null;
            };
            stmt.buf.reset();
            // checked: the parameter count comes from the server's own Describe response, which frames
            // it as a 16-bit field, so it is exactly what prepareForBind takes.
            stmt.prepareForBind(@intCast(describe.param_oids.len)) catch |e| {
                _ = noteExecError(e);
                stmt.deinit();
                return null;
            };

            for (values) |val| {
                stmt.bind(val) catch |e| {
                    _ = noteExecError(e);
                    stmt.deinit();
                    return null;
                };
            }
            return stmt.execute() catch |e| {
                _ = noteExecError(e);
                stmt.deinit();
                return null;
            };
        }
    }

    // CACHE MISS: prepare the statement
    trace("execWithParamsDynamic: CACHE MISS name={s} conn={x} sql={s}", .{
        if (name) |n| n else "(none)",
        @intFromPtr(conn),
        sql[0..@min(sql.len, 80)],
    });

    if (name) |n| {
        // Named statement: prepare with describe_allocator so we can cache
        var stmt = pg.Stmt.init(conn, opts) catch |e| return noteExecError(e);
        errdefer stmt.deinit();

        // Evict LRU if cache is full
        if (conn._stmt_cache_order.items.len >= conn._stmt_cache_max) {
            conn.stmtCacheEvictOldest();
        }

        var describe_arena = std.heap.ArenaAllocator.init(conn._allocator);
        errdefer describe_arena.deinit();
        // BEFORE the put: describe_arena is still ours, so free both stmt (which
        // also runs endFlow()) and describe_arena on failure. The errdefers above
        // never fire (this fn returns ?*Result, not !), so do it explicitly.
        stmt.prepare(sql, describe_arena.allocator()) catch |e| {
            _ = noteExecError(e);
            stmt.deinit();
            describe_arena.deinit();
            return null;
        };

        const owned_name = describe_arena.allocator().dupe(u8, n) catch |e| {
            _ = noteExecError(e);
            stmt.deinit();
            describe_arena.deinit();
            return null;
        };
        // Into the map and the LRU order together, or neither: an entry the
        // order list does not hold is one no eviction ever reaches.
        conn.stmtCacheInsert(owned_name, .{
            .arena = describe_arena,
            .param_oids = stmt.param_oids,
            .result_state = stmt.result_state,
        }) catch |e| {
            _ = noteExecError(e);
            stmt.deinit();
            describe_arena.deinit();
            return null;
        };
        // From here on describe_arena is MOVED into the map — free only stmt, never
        // describe_arena (the map owns it; a local deinit would double-free).

        for (values) |val| {
            stmt.bind(val) catch |e| {
                _ = noteExecError(e);
                stmt.deinit();
                return null;
            };
        }
        return stmt.execute() catch |e| {
            _ = noteExecError(e);
            stmt.deinit();
            return null;
        };
    } else {
        // Unnamed statement: no caching needed
        var stmt = pg.Stmt.init(conn, opts) catch |e| return noteExecError(e);
        errdefer stmt.deinit();

        // stmt.deinit() runs endFlow() so the pooled conn isn't left mid-flow.
        stmt.prepare(sql, null) catch |e| {
            _ = noteExecError(e);
            stmt.deinit();
            return null;
        };

        for (values) |val| {
            stmt.bind(val) catch |e| {
                _ = noteExecError(e);
                stmt.deinit();
                return null;
            };
        }
        return stmt.execute() catch |e| {
            _ = noteExecError(e);
            stmt.deinit();
            return null;
        };
    }
}

/// Execute a statement that carries more bind parameters than the unrolled
/// `conn.execOpts` arities cover, and report what it affected: its count, or
/// null with the failure noted for the caller's `setPgError` (`conn.err` for
/// the server's).
///
/// Behind BindComplete it ends exactly as the unrolled path does, through
/// `Conn.readExecResponse`: PostgreSQL's own count (a command whose tag
/// carries none -- DDL, BEGIN -- affected 0 rows), and on a server error the
/// ReadyForQuery that follows it is read. This path used to read the tail
/// through `Result.next()` and return at the error, leaving that
/// ReadyForQuery on the wire whenever the error was not the first message
/// behind BindComplete (`Stmt.execute` peeks for that one): a violation behind
/// a trigger's NOTICE, a failure after a SELECT's first rows. The connection
/// stayed in `.query` -- every later statement refused as busy, a block's
/// ROLLBACK unsendable -- and it reported the error itself as well as its
/// caller, raising a SystemError over the server's message.
fn execDmlDynamic(conn: *pg.Conn, sql: []const u8, values: []const ?[]const u8, opts: pg.Conn.QueryOpts) ?i64 {
    const result = execWithParamsDynamic(conn, sql, values, opts) orelse return null;
    result.deinit();
    const affected = conn.readExecResponse() catch |e| {
        pg.types.noteFailure(e);
        return null;
    };
    return affected orelse 0;
}

/// One statement `db_execute` or `db_conn_execute` sends on `conn`: its
/// affected-row count, or null with the failure noted for `setPgError`
/// (`conn.err` for the server's).
/// Parameterless, it goes as a simple-protocol message; with parameters,
/// through the extended protocol, under `opts.cache_name` when it has one.
fn execStatement(conn: *pg.Conn, sql: []const u8, values: []const ?[]const u8, opts: pg.Conn.QueryOpts) ?i64 {
    const affected = switch (values.len) {
        0 => conn.execOpts(sql, .{}, opts),
        1 => conn.execOpts(sql, .{values[0]}, opts),
        2 => conn.execOpts(sql, .{ values[0], values[1] }, opts),
        3 => conn.execOpts(sql, .{ values[0], values[1], values[2] }, opts),
        4 => conn.execOpts(sql, .{ values[0], values[1], values[2], values[3] }, opts),
        5 => conn.execOpts(sql, .{ values[0], values[1], values[2], values[3], values[4] }, opts),
        6 => conn.execOpts(sql, .{ values[0], values[1], values[2], values[3], values[4], values[5] }, opts),
        7 => conn.execOpts(sql, .{ values[0], values[1], values[2], values[3], values[4], values[5], values[6] }, opts),
        8 => conn.execOpts(sql, .{ values[0], values[1], values[2], values[3], values[4], values[5], values[6], values[7] }, opts),
        // 9+ params: the runtime bind loop.
        else => return execDmlDynamic(conn, sql, values, opts),
    } catch |e| {
        pg.types.noteFailure(e);
        return null;
    };
    return affected orelse 0;
}

// ── Python C API functions ───────────────────────────────────────────────────

/// What stands in for a withheld credential. Spelled exactly as the Python
/// side spells it (`hyperdjango.urlsafe.REDACTED`), so an operator who has
/// learned to read it in one surface reads it in all of them.
const DSN_REDACTED: []const u8 = "<redacted>";

/// A printable connection string and, if one had to be built, its buffer.
const RedactedDsn = struct {
    text: []const u8,
    owned: ?[]u8,

    fn deinit(self: RedactedDsn, alloc: std.mem.Allocator) void {
        if (self.owned) |buf| alloc.free(buf);
    }
};

/// libpq connection keywords whose value IS the credential. `passfile`,
/// `sslcert` and `sslkey` name files rather than secrets, and an operator
/// reading a failure needs to see which file was used, so they are not here.
/// The same list, for the same reason, is `urlsafe.SECRET_CONNINFO_KEYWORDS`.
const SECRET_CONNINFO_KEYWORDS = [_][]const u8{ "password", "sslpassword" };

/// ASCII whitespace, which is what libpq's conninfo parser separates on.
fn isConninfoSpace(ch: u8) bool {
    return ch == ' ' or ch == '\t' or ch == '\n' or ch == '\r' or ch == 0x0b or ch == 0x0c;
}

/// What may introduce a keyword: the start of the string, ASCII whitespace, or
/// a URL query separator. Anything else means the text merely ENDS in the
/// keyword (`reset_password=1`), which is not a libpq parameter.
fn isKeywordIntroducer(ch: u8) bool {
    return isConninfoSpace(ch) or ch == '?' or ch == '&' or ch == ';';
}

/// The index just past a secret keyword starting at `i`, or null.
fn secretKeywordEnd(dsn: []const u8, i: usize) ?usize {
    for (SECRET_CONNINFO_KEYWORDS) |kw| {
        // bounded: the slice is only taken when the keyword fits in what is
        // left, so the comparison never reads past the end.
        if (dsn.len - i < kw.len) continue;
        if (std.ascii.eqlIgnoreCase(dsn[i .. i + kw.len], kw)) return i + kw.len;
    }
    return null;
}

/// Where the value of a secret keyword that begins at `start` ends.
///
/// libpq has two value grammars, which is what `query_mode` picks between. In
/// a connection string a value may be single-quoted (`password='se cret'`,
/// with `\` escaping the next character) and otherwise runs to the next
/// unescaped blank; in a URL query it is percent-encoded, never quoted, and
/// runs to the next separator. `&` and `;` are ordinary password characters in
/// the first form, so the two must not share a terminator set or a password
/// with an `&` in it would be half-printed. An unterminated quote consumes the
/// rest of the string: withholding too much is the safe direction.
fn endOfSecretValue(dsn: []const u8, start: usize, query_mode: bool) usize {
    if (start >= dsn.len) return start;
    if (!query_mode and dsn[start] == '\'') {
        var i = start + 1;
        // bounded: the loop condition is re-tested after every advance, so the
        // two-byte step over a backslash escape ends the scan at the end of the
        // string rather than past it.
        while (i < dsn.len) {
            if (dsn[i] == '\\') {
                i += 2;
                continue;
            }
            if (dsn[i] == '\'') return i + 1;
            i += 1;
        }
        return dsn.len;
    }
    var i = start;
    // bounded: same two-byte escape step, same re-tested condition.
    while (i < dsn.len) {
        const ch = dsn[i];
        if (!query_mode and ch == '\\') {
            i += 2;
            continue;
        }
        if (isConninfoSpace(ch)) return i;
        if (query_mode and (ch == '&' or ch == ';' or ch == '#')) return i;
        i += 1;
    }
    return dsn.len;
}

/// What one redaction pass did.
const RedactStep = union(enum) {
    /// Nothing in this string is the pass's business.
    unchanged,
    /// A new buffer, the caller's to free.
    replaced: []u8,
    /// The redacted form could not be built. Print nothing rather than the
    /// original, which still holds the credential.
    withhold,
};

/// Replace the value of every libpq secret keyword in `dsn` with the mask.
///
/// PostgreSQL accepts, and this platform passes through, libpq's KEYWORD form
/// — `host=db user=app password=secret dbname=orders` — which the userinfo
/// rule below cannot see anything in, so such a `DATABASE_URL` used to reach
/// the refusal of a string that is not a URL whole. The same keyword also
/// appears in a URL's query, where libpq reads it as the same parameter, so
/// this runs over every string whatever its shape.
///
/// Everything else survives: the keyword, its `=`, the blanks libpq allows
/// around it, and every other parameter.
fn redactConninfoSecrets(alloc: std.mem.Allocator, dsn: []const u8) RedactStep {
    var out: std.ArrayList(u8) = .empty;
    var copied: usize = 0;
    var found = false;
    while (nextConninfoSecret(dsn, copied)) |secret| {
        found = true;
        out.appendSlice(alloc, dsn[copied..secret.start]) catch {
            out.deinit(alloc);
            return .withhold;
        };
        out.appendSlice(alloc, DSN_REDACTED) catch {
            out.deinit(alloc);
            return .withhold;
        };
        copied = secret.end;
    }
    if (!found) {
        out.deinit(alloc);
        return .unchanged;
    }
    out.appendSlice(alloc, dsn[copied..]) catch {
        out.deinit(alloc);
        return .withhold;
    };
    const owned = out.toOwnedSlice(alloc) catch {
        out.deinit(alloc);
        return .withhold;
    };
    return .{ .replaced = owned };
}

/// One credential of a DSN, as the span of the DSN `redactDsn` withholds.
const SecretSpan = struct { start: usize, end: usize };

/// The libpq keyword whose value may CARRY a credential: a user name typed as
/// `name:password`, the shape of a URL's userinfo pasted into the user field.
/// PostgreSQL would look up a role by that whole name and echo it back in its
/// refusal, so the part after the first colon is withheld like a password.
/// The same rule is `urlsafe.PAIRED_CONNINFO_KEYWORDS`.
const PAIRED_CONNINFO_KEYWORD: []const u8 = "user";

/// The index just past the paired keyword starting at `i`, or null.
fn pairedKeywordEnd(dsn: []const u8, i: usize) ?usize {
    const kw = PAIRED_CONNINFO_KEYWORD;
    // bounded: the slice is only taken when the keyword fits in what is left.
    if (dsn.len - i < kw.len) return null;
    if (std.ascii.eqlIgnoreCase(dsn[i .. i + kw.len], kw)) return i + kw.len;
    return null;
}

/// The credential inside a user name value spanning `start..end`: what follows
/// its first colon -- a raw `:`, or in a URL query the `%3A` that decodes to
/// one -- to the end of the value (inside its quotes, when it is quoted).
/// Null when the name holds no colon.
fn pairedSecretIn(dsn: []const u8, start: usize, end: usize, query_mode: bool) ?SecretSpan {
    var inner_start = start;
    var inner_end = end;
    if (!query_mode and end - start >= 2 and dsn[start] == '\'' and dsn[end - 1] == '\'') {
        inner_start += 1;
        inner_end -= 1;
    }
    var i = inner_start;
    // bounded: `i` stays below `inner_end`, itself at most the DSN's length,
    // and the three-byte escape is read only when three bytes remain.
    while (i < inner_end) : (i += 1) {
        if (dsn[i] == ':') return .{ .start = i + 1, .end = inner_end };
        if (query_mode and dsn[i] == '%' and inner_end - i >= 3 and dsn[i + 1] == '3' and (dsn[i + 2] == 'A' or dsn[i + 2] == 'a')) {
            return .{ .start = i + 3, .end = inner_end };
        }
    }
    return null;
}

/// Where the value of a keyword ending at `after_kw` starts (past libpq's
/// optional blanks around its `=`), or null when no `=` follows it.
fn keywordValueStart(dsn: []const u8, after_kw: usize) ?usize {
    var j = after_kw;
    while (j < dsn.len and isConninfoSpace(dsn[j])) : (j += 1) {}
    if (j >= dsn.len or dsn[j] != '=') return null;
    j += 1;
    while (j < dsn.len and isConninfoSpace(dsn[j])) : (j += 1) {}
    return j;
}

/// The VALUE of the next libpq secret keyword in `dsn` at or after `from` --
/// or, for the paired keyword (`user`), the credential its value carries.
/// The one scan behind `redactConninfoSecrets` and `redactEchoedSecrets`, so
/// the two withhold the same bytes.
fn nextConninfoSecret(dsn: []const u8, from: usize) ?SecretSpan {
    var i = from;
    while (i < dsn.len) {
        // bounded: `i` is below the length here and `i - 1` is only read when
        // `i` is past the start, so both indexes are inside the slice.
        if (i != 0 and !isKeywordIntroducer(dsn[i - 1])) {
            i += 1;
            continue;
        }
        const query_mode = i != 0 and (dsn[i - 1] == '?' or dsn[i - 1] == '&' or dsn[i - 1] == ';');
        if (secretKeywordEnd(dsn, i)) |after_kw| {
            if (keywordValueStart(dsn, after_kw)) |j| {
                return .{ .start = j, .end = endOfSecretValue(dsn, j, query_mode) };
            }
        } else if (pairedKeywordEnd(dsn, i)) |after_kw| {
            if (keywordValueStart(dsn, after_kw)) |j| {
                if (pairedSecretIn(dsn, j, endOfSecretValue(dsn, j, query_mode), query_mode)) |span| return span;
            }
        }
        i += 1;
    }
    return null;
}

/// Blank the password of a URL's userinfo.
///
/// It scans rather than parses, so it redacts the strings that failed to parse
/// too: `scheme://user:password@host/db` becomes
/// `scheme://user:<redacted>@host/db`, with the userinfo split at the LAST `@`
/// of the authority and the password taken from the FIRST `:` after the scheme
/// — how `urlsplit` splits it, so both sides withhold the same bytes.
/// Everything an operator needs in order to act — scheme, user, host, port,
/// database, query — survives.
///
/// A string that never opened an authority — `postgres:/user:pass@host/db`,
/// the missed slash, which the URL grammar reads as a path and which therefore
/// reaches the refusal of a string that is not a URL with a credential in it — is
/// searched to the end of its query rather than to the end of its authority. A
/// credential typed into a malformed URL is still a credential. The widening
/// cannot reach a well-formed one, whose authority ends at the first `/`.
///
/// A string with no `:` that introduces a password has nothing to withhold.
fn redactUrlUserinfo(alloc: std.mem.Allocator, dsn: []const u8) RedactStep {
    const secret = urlUserinfoSecret(dsn) orelse return .unchanged;
    const out = alloc.print("{s}{s}{s}", .{
        dsn[0..secret.start],
        DSN_REDACTED,
        dsn[secret.end..],
    }) catch return .withhold;
    return .{ .replaced = out };
}

/// The password of a URL's userinfo, as `redactUrlUserinfo` finds it (see
/// there for the scan); null when no `:` introduces one.
fn urlUserinfoSecret(dsn: []const u8) ?SecretSpan {
    // Where a credential could start: after `scheme://` when there is an
    // authority, after `scheme:` when there is not.
    const r = userinfoRegion(dsn) orelse return null;
    const region = dsn[r.start..r.end];
    const at = std.mem.findScalarLast(u8, region, '@') orelse return null;
    const colon = std.mem.findScalar(u8, region[0..at], ':') orelse return null;
    return .{ .start = r.start + colon + 1, .end = r.start + at };
}

/// A URL's region that may hold userinfo, as `urlUserinfoSecret` scans it:
/// the authority (or, with no authority, the widened region), and where it
/// ends.
const UserinfoRegion = struct { start: usize, end: usize, has_authority: bool };

fn userinfoRegion(dsn: []const u8) ?UserinfoRegion {
    const has_authority = std.mem.find(u8, dsn, "://");
    const search_start = if (has_authority) |sep|
        sep + 3
    else
        (std.mem.findScalar(u8, dsn, ':') orelse return null) + 1;
    const terminators: []const u8 = if (has_authority == null) "?#" else "/?#";
    const region_end = std.mem.findAnyPos(u8, dsn, search_start, terminators) orelse dsn.len;
    return .{ .start = search_start, .end = region_end, .has_authority = has_authority != null };
}

/// The credentials a malformed URL put where a NAME goes, which the server
/// then echoes in its refusal (`role "..." does not exist`, `database "..."
/// does not exist`) and the userinfo rule does not see:
///
/// * a user name holding a percent-encoded colon (`svc%3Asecret@host`): the
///   `user:password` pair typed with its colon escaped, so the parser reads it
///   as one user name -- what follows the escape, to the end of the user name;
/// * a database name holding userinfo (`postgresql://host:5432/svc:secret@host/db`,
///   the authority written twice): the password of a `name:password@` in the
///   path -- whether or not the authority has userinfo of its own (a caller
///   that fills in a default user gives it some).
///
/// `urlsafe._misplaced_credential_spans` is the identical scan.
fn misplacedUrlSecrets(dsn: []const u8) [2]?SecretSpan {
    var out: [2]?SecretSpan = .{ null, null };
    const region = userinfoRegion(dsn) orelse return out;
    const text = dsn[region.start..region.end];
    if (std.mem.findScalarLast(u8, text, '@')) |at| {
        const user_end = std.mem.findScalar(u8, text[0..at], ':') orelse at;
        var i: usize = 0;
        // bounded: the three-byte escape is read only when three bytes remain
        // before the end of the user name.
        while (i + 3 <= user_end) : (i += 1) {
            if (text[i] == '%' and text[i + 1] == '3' and (text[i + 2] == 'A' or text[i + 2] == 'a')) {
                out[0] = .{ .start = region.start + i + 3, .end = region.start + user_end };
                break;
            }
        }
    }
    if (!region.has_authority or region.end >= dsn.len or dsn[region.end] != '/') return out;
    const path_start = region.end + 1;
    const path_end = std.mem.findAnyPos(u8, dsn, path_start, "?#") orelse dsn.len;
    const path = dsn[path_start..path_end];
    const at = std.mem.findScalarLast(u8, path, '@') orelse return out;
    const colon = std.mem.findScalar(u8, path[0..at], ':') orelse return out;
    out[1] = .{ .start = path_start + colon + 1, .end = path_start + at };
    return out;
}

/// Withhold the credentials `misplacedUrlSecrets` finds. The first (in the
/// authority) always precedes the second (in the path), so they splice in
/// order.
fn redactMisplacedUrlCredentials(alloc: std.mem.Allocator, dsn: []const u8) RedactStep {
    const spans = misplacedUrlSecrets(dsn);
    if (spans[0] == null and spans[1] == null) return .unchanged;
    var out: std.ArrayList(u8) = .empty;
    var copied: usize = 0;
    for (spans) |maybe| if (maybe) |span| {
        out.appendSlice(alloc, dsn[copied..span.start]) catch {
            out.deinit(alloc);
            return .withhold;
        };
        out.appendSlice(alloc, DSN_REDACTED) catch {
            out.deinit(alloc);
            return .withhold;
        };
        copied = span.end;
    };
    out.appendSlice(alloc, dsn[copied..]) catch {
        out.deinit(alloc);
        return .withhold;
    };
    const owned = out.toOwnedSlice(alloc) catch {
        out.deinit(alloc);
        return .withhold;
    };
    return .{ .replaced = owned };
}

/// The names a connection SENT the server, whose echo the server's refusal
/// may carry: the credential `name:password` would put in a user name, and the
/// `name:password@` a database name would hold, are withheld from it (the
/// same shapes the DSN rules withhold), for the callers that hold the target
/// rather than the connection string.
const SentNames = struct {
    user: ?[]const u8 = null,
    database: ?[]const u8 = null,
};

/// The credential a sent user name carries (after its first colon), if any.
fn sentUserSecret(user: []const u8) ?[]const u8 {
    const colon = std.mem.findScalar(u8, user, ':') orelse return null;
    return user[colon + 1 ..];
}

/// The password of the userinfo a sent database name holds, if any.
fn sentDatabaseSecret(database: []const u8) ?[]const u8 {
    const at = std.mem.findScalarLast(u8, database, '@') orelse return null;
    const colon = std.mem.findScalar(u8, database[0..at], ':') orelse return null;
    return database[colon + 1 .. at];
}

/// `text` -- what a SERVER said about a connection made from `dsn` -- with
/// every credential of `dsn` withheld from it, as `redactDsn` withholds them
/// from the DSN itself.
///
/// The server echoes what it was sent (a database or role name), and a
/// malformed DSN sends a credential as one: `postgresql:/user:secret@host/db`,
/// the missed slash, puts `user:secret@host/db` in the database name, and the
/// server's `database "..." does not exist` then prints it. Each credential is
/// matched as the DSN holds it, unquoted, and percent-decoded (what was sent);
/// `password` is the one sent in the authentication exchange. The longest is
/// matched first, so one credential containing another is withheld whole. A
/// redaction that cannot be built withholds the whole text.
fn redactEchoedSecrets(
    alloc: std.mem.Allocator,
    text: []const u8,
    dsn: []const u8,
    password: ?[]const u8,
    sent: SentNames,
) RedactedDsn {
    const withheld = RedactedDsn{ .text = DSN_REDACTED, .owned = null };
    var secrets: std.ArrayList([]const u8) = .empty;
    defer secrets.deinit(alloc);
    var decoded: std.ArrayList([]u8) = .empty;
    defer {
        for (decoded.items) |buf| alloc.free(buf);
        decoded.deinit(alloc);
    }
    if (password) |pw| secrets.append(alloc, pw) catch return withheld;
    if (sent.user) |user| if (sentUserSecret(user)) |secret| {
        secrets.append(alloc, secret) catch return withheld;
    };
    if (sent.database) |database| if (sentDatabaseSecret(database)) |secret| {
        secrets.append(alloc, secret) catch return withheld;
    };
    // Every span the DSN rules withhold, as the DSN holds it (unquoted) and
    // percent-decoded -- what the parser sent.
    var spans: std.ArrayList(SecretSpan) = .empty;
    defer spans.deinit(alloc);
    var from: usize = 0;
    while (nextConninfoSecret(dsn, from)) |span| : (from = span.end) {
        spans.append(alloc, span) catch return withheld;
    }
    if (urlUserinfoSecret(dsn)) |span| spans.append(alloc, span) catch return withheld;
    for (misplacedUrlSecrets(dsn)) |maybe| if (maybe) |span| {
        spans.append(alloc, span) catch return withheld;
    };
    for (spans.items) |span| {
        const value = dsn[span.start..span.end];
        const bare = if (value.len >= 2 and value[0] == '\'' and value[value.len - 1] == '\'')
            value[1 .. value.len - 1]
        else
            value;
        secrets.append(alloc, bare) catch return withheld;
        if (percentDecoded(alloc, bare) catch return withheld) |plain| {
            decoded.append(alloc, plain) catch {
                alloc.free(plain);
                return withheld;
            };
            secrets.append(alloc, plain) catch return withheld;
        }
    }
    std.mem.sort([]const u8, secrets.items, {}, longerFirst);

    var out: std.ArrayList(u8) = .empty;
    var changed = false;
    var i: usize = 0;
    scan: while (i < text.len) {
        for (secrets.items) |secret| {
            if (secret.len == 0 or !std.mem.startsWith(u8, text[i..], secret)) continue;
            out.appendSlice(alloc, DSN_REDACTED) catch {
                out.deinit(alloc);
                return withheld;
            };
            i += secret.len;
            changed = true;
            continue :scan;
        }
        out.append(alloc, text[i]) catch {
            out.deinit(alloc);
            return withheld;
        };
        i += 1;
    }
    if (!changed) {
        out.deinit(alloc);
        return .{ .text = text, .owned = null };
    }
    const owned = out.toOwnedSlice(alloc) catch {
        out.deinit(alloc);
        return withheld;
    };
    return .{ .text = owned, .owned = owned };
}

fn longerFirst(_: void, a: []const u8, b: []const u8) bool {
    return a.len > b.len;
}

/// `raw` with its `%XX` escapes decoded, as the DSN parser decodes a URL
/// component before sending it; null when it has none or one is malformed
/// (the parser would have refused that DSN, so nothing decoded was sent).
fn percentDecoded(alloc: std.mem.Allocator, raw: []const u8) !?[]u8 {
    if (std.mem.findScalar(u8, raw, '%') == null) return null;
    var out: std.ArrayList(u8) = .empty;
    errdefer out.deinit(alloc);
    var i: usize = 0;
    while (i < raw.len) {
        if (raw[i] != '%') {
            try out.append(alloc, raw[i]);
            i += 1;
            continue;
        }
        // bounded: the escape is read only when two bytes follow the `%`.
        if (raw.len - i < 3) {
            out.deinit(alloc);
            return null;
        }
        const byte = std.fmt.parseInt(u8, raw[i + 1 .. i + 3], 16) catch {
            out.deinit(alloc);
            return null;
        };
        try out.append(alloc, byte);
        i += 3;
    }
    return try out.toOwnedSlice(alloc);
}

/// A connection string with its password blanked, ready to go in a message.
///
/// A DSN is the most-printed piece of configuration this platform has and it
/// carries a credential in the middle of it. The paths that print one are the
/// failures — a connect that was refused, a string that would not parse —
/// which is exactly when the output is pasted into a ticket or captured as a
/// CI artifact. So this is the ONE place a DSN is made printable on this side,
/// and nothing in this file names a connection string in a message without it.
///
/// Three rules, in this order, because a connection string may be either shape
/// and a URL may carry both: libpq's secret KEYWORDS and the credential a
/// `user=name:password` carries (`redactConninfoSecrets`), then a URL's
/// userinfo (`redactUrlUserinfo`), then the credentials a malformed URL put
/// where a name goes (`redactMisplacedUrlCredentials`).
/// `hyperdjango.urlsafe.redact_url_password` runs the identical pair, and
/// `scripts/test_conninfo_keyword_redaction.py` holds the two sides to the
/// same answer byte for byte.
///
/// A string neither rule finds anything in is handed back as it came; a
/// redaction that cannot be built withholds the whole value rather than print
/// it.
fn redactDsn(alloc: std.mem.Allocator, dsn: []const u8) RedactedDsn {
    var text: []const u8 = dsn;
    var owned: ?[]u8 = null;
    switch (redactConninfoSecrets(alloc, text)) {
        .unchanged => {},
        .replaced => |buf| {
            text = buf;
            owned = buf;
        },
        .withhold => return .{ .text = DSN_REDACTED, .owned = null },
    }
    switch (redactUrlUserinfo(alloc, text)) {
        .unchanged => {},
        .replaced => |buf| {
            if (owned) |old| alloc.free(old);
            text = buf;
            owned = buf;
        },
        .withhold => {
            if (owned) |old| alloc.free(old);
            return .{ .text = DSN_REDACTED, .owned = null };
        },
    }
    switch (redactMisplacedUrlCredentials(alloc, text)) {
        .unchanged => {},
        .replaced => |buf| {
            if (owned) |old| alloc.free(old);
            text = buf;
            owned = buf;
        },
        .withhold => {
            if (owned) |old| alloc.free(old);
            return .{ .text = DSN_REDACTED, .owned = null };
        },
    }
    return .{ .text = text, .owned = owned };
}

/// How every message this file raises names a connection string: LAST, after
/// this label, rendered by `redactDsn`. One rule for every such message — the
/// URL refusals of `_db_configure`, `_dsn_parse` and `_db_listen`, and the
/// connect failures — so an operator, a log scrubber or a test finds the
/// string the same way in each (everything after the first label), and no
/// text the message carries after it (an error name, the attempt accounting,
/// a server's words) can be read as part of it. Published on the module as
/// `DSN_LABEL` so the Python side reads this constant rather than a copy.
pub const DSN_LABEL = "; connection string: ";

/// Which Python exception a URL that is not a URL at all raises (the entry
/// points differ: a refused PARAMETER is always a ValueError).
const InvalidUrlRaises = enum { runtime_error, value_error };

/// Raise what `conn_url.parse` refused `dsn` for, `context` before it, the
/// connection string after `DSN_LABEL`.
fn raiseUrlRefusal(
    comptime context: []const u8,
    comptime invalid_raises: InvalidUrlRaises,
    err: conn_url.Error,
    refusal: *const conn_url.Refusal,
    dsn: []const u8,
) void {
    if (err == error.OutOfMemory) {
        _ = c.PyErr_NoMemory();
        return;
    }
    const safe = redactDsn(allocator, dsn);
    defer safe.deinit(allocator);
    if (err == error.InvalidUrl) {
        const fmt = context ++ "the connection string {s}" ++ DSN_LABEL ++ "{s}";
        switch (invalid_raises) {
            .runtime_error => py.setError(fmt, .{ refusal.reason, safe.text }),
            .value_error => py.setValueError(fmt, .{ refusal.reason, safe.text }),
        }
        return;
    }
    py.setValueError(
        context ++ "connection URL parameter '{s}' {s}" ++ DSN_LABEL ++ "{s}",
        .{ refusal.name(), refusal.reason, safe.text },
    );
}

/// Widest `search_path` this driver will put in a startup message. A search
/// path is a comma-separated list of schema names, each at most PostgreSQL's
/// 63-byte identifier limit; this holds a generous eight of them with their
/// separators and quoting, and refuses anything past it rather than handing an
/// unbounded caller string to the wire.
const MAX_SEARCH_PATH_LEN: usize = conn_url.MAX_SEARCH_PATH_LEN;

/// A pool rotation limit as `_db_configure` takes it: None (or omitted) is no
/// limit, an int is at least 1. Anything else -- 0, a negative, a non-int --
/// sets a Python exception naming `what` and fails: 0 is not a spelling of
/// "off" (the settings' `none` is).
fn rotationLimit(obj: ?*c.PyObject, comptime what: []const u8) error{Refused}!?i64 {
    const value = obj orelse return null;
    if (value == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct))) return null;
    if (c.PyLong_Check(value) == 0) {
        py.setTypeError(what ++ " must be an int or None", .{});
        return error.Refused;
    }
    const n = c.PyLong_AsLongLong(value);
    if (n == -1 and c.PyErr_Occurred() != null) return error.Refused;
    if (n < 1) {
        py.setValueError(what ++ " must be at least 1, or None for no limit; got {d}", .{n});
        return error.Refused;
    }
    return n;
}

pub fn db_configure(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_str: [*c]const u8 = null;
    var pool_size: c_int = 16;
    var connect_timeout_ms: c_int = 10000; // 10s default
    var query_timeout_ms: c_int = 0; // 0 = no query timeout
    // Rotation limits (POOL_MAX_QUERIES, POOL_MAX_LIFETIME_SECONDS): None is
    // no rotation by that rule, as the settings spell it; 0 is refused, never
    // read as "off". Omitted is None.
    var max_queries_obj: ?*c.PyObject = null;
    var max_lifetime_obj: ?*c.PyObject = null;
    // Connections opened before this call returns; every other slot is filled
    // on demand by the acquire that needs it. 0 = let the pool pick its safe
    // minimum (enough to prove host/credentials/database at configure time).
    var connect_on_init: c_int = 0;
    // The schema search path every connection of this pool lives in. Absent or
    // empty leaves the server's own default (`"$user", public`) alone.
    var search_path_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "si|iiOOiz", &conn_str, &pool_size, &connect_timeout_ms, &query_timeout_ms, &max_queries_obj, &max_lifetime_obj, &connect_on_init, &search_path_c) == 0) return null;
    const max_queries_per_conn = rotationLimit(max_queries_obj, "max_queries_per_conn (POOL_MAX_QUERIES)") catch return null;
    const max_conn_lifetime_s = rotationLimit(max_lifetime_obj, "max_conn_lifetime (POOL_MAX_LIFETIME_SECONDS)") catch return null;
    // Every socket this pool opens carries the transport settings as they
    // resolve now, and its waiters wait the acquire budget the settings name.
    if (!pullSocketSettings()) return null;
    const acquire_timeout_ms = pullPoolAcquireTimeoutMs() orelse return null;

    const uri_str = std.mem.span(conn_str);
    // The pool size is decided in Python and passed here, always. There is
    // exactly one equation for it (`capacity.resolve_pool_size`, reached
    // through `database.resolve_pool_capacity`), because the number has to
    // agree with the worker count the server starts: pg.zig pins one
    // connection per worker thread for the life of the process, so a pool
    // below that count leaves the excess workers blocked in pool.acquire with
    // nothing that will ever wake them.
    //
    // This used to auto-tune a 0/out-of-range value to min(max(cpu*2, 32),
    // 128). That branch could not fire — every caller passes a positive size —
    // and while it sat here unreachable the doctor reported ITS formula as the
    // process's pool size, which on any machine where cpu*2 differs from the
    // worker budget described a pool that did not exist. A second equation
    // that nothing runs is worse than no equation, so the range is a
    // requirement now and a caller outside it is told rather than quietly
    // given a different pool than it asked for.
    if (pool_size <= 0 or pool_size > 1024) {
        py.setValueError("pool_size must be 1..1024, got {d}", .{pool_size});
        return null;
    }
    const size: u16 = @intCast(pool_size);

    // The explicit schema argument is bounded before anything else reads it:
    // a search path is a list of identifiers, each at most 63 bytes, and a
    // startup packet is not where a caller should discover it passed a
    // document. Python validates the SHAPE (`conf.validate_search_path`); this
    // is the width the wire will carry.
    const explicit_search_path: ?[]const u8 = if (search_path_c != null) std.mem.span(search_path_c) else null;
    if (explicit_search_path) |requested| {
        if (requested.len > MAX_SEARCH_PATH_LEN) {
            py.setValueError(
                "search_path must be at most {d} bytes, got {d}",
                .{ MAX_SEARCH_PATH_LEN, requested.len },
            );
            return null;
        }
    }

    // The URL is read by the one parser every native entry point shares
    // (`dsn.zig`): the address is percent-decoded as libpq decodes it, and
    // every query parameter is honoured or refused by name — never dropped.
    //
    // What it produces as startup parameters is what every connection of this
    // pool is opened with, which is why settings live there rather than in a
    // `SET` after connect: a pool grows connections on demand, hands a
    // permanently owned slot to each worker thread, reopens what drops, and
    // pins a connection for the length of a transaction, so a statement issued
    // once reaches exactly ONE of those connections. A startup parameter
    // reaches all of them, including the ones opened long after this returns.
    //
    // Two of them are the driver's own. The session timezone is always UTC:
    // PostgreSQL renders TIMESTAMPTZ in the session zone and the decoder
    // attaches `tzinfo=utc` to what it receives, so any other zone hands back a
    // wall clock wearing a UTC label. The statement timeout is the caller's
    // `query_timeout` when one is given. The schema is the caller's explicit
    // argument, else the URL's.
    var refusal: conn_url.Refusal = .{};
    var target = conn_url.parse(allocator, uri_str, .{
        .search_path = explicit_search_path,
        .statement_timeout_ms = if (query_timeout_ms > 0) @intCast(query_timeout_ms) else 0,
    }, defaultPgUser(), &refusal) catch |err| {
        raiseUrlRefusal("", .runtime_error, err, &refusal, uri_str);
        return null;
    };
    // `pg.Pool.init` copies every string it keeps into the pool's own arena,
    // which the pool's last reference frees, so the parsed target is this
    // call's alone and is freed on every exit. It used to be handed over to a
    // pool that never freed it: each open/close cycle left the URL's decoded
    // parts and startup parameters behind.
    defer target.deinit();

    const user_str = target.username;
    const db_name = target.database;
    const pw_str = target.password;

    // Connect timeout: clamp to sane range (100ms..300s), default 10s
    const conn_timeout: u32 = if (connect_timeout_ms > 0)
        @intCast(@min(@max(connect_timeout_ms, 100), 300_000))
    else
        10_000;

    const startup_params: ?std.StringHashMap([]const u8) = target.params;

    // Allocate a pool slot in the registry.
    // Eager-connect count: clamped to the pool size, and left null (pool's own
    // safe minimum) when the caller names nothing. The pool grows the rest on
    // demand, so this is a pre-warm knob, not a capacity one.
    const eager: ?u16 = if (connect_on_init > 0)
        @intCast(@min(connect_on_init, @as(c_int, size)))
    else
        null;

    // Two budgets, never one: `conn_timeout` bounds a connect (name lookup,
    // handshake, the retries between), `acquire_timeout_ms` bounds the wait
    // for a connection another thread holds. They used to be the same number,
    // so a caller that needed waiters to wait long had to give a dead host as
    // long to be found, and one that wanted a dead host found fast had waiters
    // give up as fast.
    const new_pool = pg.Pool.init(allocator, .{
        .size = size,
        .connect_on_init_count = eager,
        .timeout = acquire_timeout_ms,
        .max_queries_per_conn = if (max_queries_per_conn) |n| @intCast(n) else null,
        .max_conn_lifetime = max_conn_lifetime_s,
        .on_catalog_failure = noteCatalogFailure,
        .connect = .{
            .hosts = target.hosts,
            .tls = target.tls,
            .gss = target.gss,
            .target_session_attrs = target.target_session_attrs,
            .load_balance_hosts = target.load_balance_hosts,
            .connect_timeout_ms = conn_timeout,
        },
        .auth = .{
            .username = user_str,
            .database = db_name,
            .password = pw_str,
            .timeout = conn_timeout,
            .startup_parameters = startup_params,
            .channel_binding = target.tls.channel_binding,
        },
    }) catch |err| {
        // The error alone: host, user and database are parts of the
        // connection string, which a malformed one can carry a credential in.
        trace("db_configure: FAILED to create pool err={}", .{err});
        // Surface the specific Zig error variant in the Python message
        // (was: every cause collapsed into "Failed to connect"). Now you
        // see e.g. "...err=ConnectionRefused" vs "...err=DnsResolveFailed"
        // vs "...err=SocketCreateFailed" vs "...err=AuthenticationFailed".
        // Append the handshake accounting when there is any: the error name
        // alone cannot distinguish a server that refused instantly from one
        // that never answered and consumed the whole budget.
        // The DSN in this message is the operator's map back to what was tried
        // — scheme, user, host, port, database — and it is also where the
        // password lives. It goes through the redactor, which keeps the map and
        // drops the credential: a connect failure is the single most-quoted
        // message this driver produces.
        const safe = redactDsn(allocator, uri_str);
        defer safe.deinit(allocator);
        // The server's own words, when it was the server that refused: an
        // unknown database or a failed authentication is something the
        // operator fixes, and only PostgreSQL's message says which. Taken on
        // every failure so a refusal never outlives the error it explains.
        const server_refusal = pg.pool.takeServerRefusal();
        defer if (server_refusal) |r| r.deinit();
        if (server_refusal) |r| {
            if (err == error.PG) {
                const hf = pg.pool.takeHandshakeFailure() orelse pg.pool.HandshakeFailure{};
                // The server echoes what it was sent; a malformed DSN can send
                // a credential as a database or role name.
                const sent: SentNames = .{ .user = user_str, .database = db_name };
                const said = redactEchoedSecrets(allocator, r.message, uri_str, pw_str, sent);
                defer said.deinit(allocator);
                const detail = redactEchoedSecrets(allocator, r.detail, uri_str, pw_str, sent);
                defer detail.deinit(allocator);
                // The server's SQLSTATE (3D000, 28P01, ...) is the error's
                // code; 08001 is for a connect no server answered.
                py.setConnectRefused(
                    r.code,
                    "Failed to connect to database: the server refused it: {s} (SQLSTATE {s}){s}{s} (after {d} attempt(s), {d}ms, budget {d}ms)" ++ DSN_LABEL ++ "{s}",
                    .{
                        said.text,
                        r.code,
                        if (detail.text.len > 0) "; " else "",
                        detail.text,
                        hf.attempts,
                        hf.elapsed_ms,
                        hf.budget_ms,
                        safe.text,
                    },
                );
                return null;
            }
        }
        // The reason TLS gave, when TLS (or the files it reads) is what
        // failed: "certificate verify failed: hostname mismatch" says what to
        // fix where the error name alone does not.
        const tls_failure = pg.tls.takeFailure();
        const tls_text: []const u8 = if (tls_failure) |*f| f.text() else "";
        const tls_sep: []const u8 = if (tls_failure != null) ": " else "";
        // bounded: the clause is written through a fixed writer that stops at the
        // buffer's end (HostOutcomes.MAX hosts, each label at most LABEL_BYTES).
        var hosts_buf: [1024]u8 = undefined;
        const hosts_text = hostOutcomesClause(&hosts_buf);
        if (pg.pool.takeHandshakeFailure()) |hf| {
            py.setDbError(
                SQLSTATE_CONNECT_FAILED,
                "",
                "Failed to connect to database (err={s}{s}{s}, after {d} attempt(s), {d}ms, budget {d}ms{s})" ++ DSN_LABEL ++ "{s}",
                .{ @errorName(err), tls_sep, tls_text, hf.attempts, hf.elapsed_ms, hf.budget_ms, hosts_text, safe.text },
            );
        } else {
            py.setDbError(SQLSTATE_CONNECT_FAILED, "", "Failed to connect to database (err={s}{s}{s}{s})" ++ DSN_LABEL ++ "{s}", .{ @errorName(err), tls_sep, tls_text, hosts_text, safe.text });
        }
        return null;
    };

    // Find a free slot in the pool registry, or grow it. Nothing Python runs
    // under the registry lock (a query's slow path takes it too): the answer
    // is decided under it and raised or returned after it.
    const handle: i64 = blk: {
        pool_registry_mutex.lock();
        defer pool_registry_mutex.unlock();
        break :blk registryInsertLocked(new_pool) orelse -1;
    };
    if (handle < 0) {
        new_pool.deinit();
        py.setError("Failed to register pool (registry full at {d} open pools, or out of memory)", .{MAX_POOL_INDEX});
        return null;
    }

    @atomicStore(i64, &active_pool_handle, handle, .release);

    trace("db_configure: handle={d} pool={x} pool_count={d}", .{ handle, @intFromPtr(new_pool), registeredPoolCount() });
    return py.newInt(handle);
}

// ── _dsn_parse / _dsn_parameters ─────────────────────────────────────────────

fn optStr(v: ?[]const u8) ?*c.PyObject {
    if (v) |s| return py.newString(s);
    return py.pyNone();
}

fn sessionAttrsText(a: pg.SessionAttrs) []const u8 {
    return switch (a) {
        .any => "any",
        .read_write => "read-write",
        .read_only => "read-only",
        .primary => "primary",
        .standby => "standby",
        .prefer_standby => "prefer-standby",
    };
}

/// _dsn_parse(url) -> dict: what the native driver reads `url` to mean — the
/// hosts it will try (with whether the password file supplied a password for
/// each), the TLS mode and files, host selection, the service and password
/// file read, and the startup settings. Raises ValueError naming a refused
/// parameter, exactly as `_db_configure` would. Reads the service and password
/// files as a connect would; opens no connection. Passwords are never
/// returned, only whether there is one.
pub fn db_dsn_parse(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var url_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "s", &url_c) == 0) return null;
    const url = std.mem.span(url_c);
    var refusal: conn_url.Refusal = .{};
    var target = conn_url.parse(allocator, url, .{}, defaultPgUser(), &refusal) catch |err| {
        raiseUrlRefusal("", .value_error, err, &refusal, url);
        return null;
    };
    defer target.deinit();

    const out = c.PyDict_New() orelse return null;
    if (!fillDsnDict(out, &target)) {
        c.Py_DecRef(out);
        return null;
    }
    return out;
}

/// `_dsn_parse`'s dict, filled from `target`; false with a Python error set.
fn fillDsnDict(out: *c.PyObject, target: *const conn_url.Target) bool {
    return fillDsnDictOr(out, target) orelse false;
}

fn fillDsnDictOr(out: *c.PyObject, target: *const conn_url.Target) ?bool {
    const hosts = py.newList(target.hosts.len) orelse return null;
    if (!py.dictSetStringOwned(out, "hosts", hosts)) return null;
    for (target.hosts, 0..) |h, i| {
        const entry = c.PyDict_New() orelse return null;
        // PyList_SetItem steals `entry`; filled after, through the borrowed
        // pointer the list now owns.
        // checked: i is below hosts.len, the list's own length.
        if (c.PyList_SetItem(hosts, @intCast(i), entry) != 0) return null;
        if (!py.dictSetStringOwned(entry, "host", py.newString(h.host))) return null;
        if (!py.dictSetStringOwned(entry, "port", py.newInt(h.port))) return null;
        if (!py.dictSetStringOwned(entry, "hostaddr", optStr(h.hostaddr))) return null;
        if (!py.dictSetStringOwned(entry, "unix", c.PyBool_FromLong(@intFromBool(h.hostaddr == null and h.host.len > 0 and h.host[0] == '/')))) return null;
        if (!py.dictSetStringOwned(entry, "has_passfile_password", c.PyBool_FromLong(@intFromBool(h.passfile_password != null)))) return null;
    }
    const cfg = target.tls;
    if (!py.dictSetStringOwned(out, "user", py.newString(target.username))) return null;
    if (!py.dictSetStringOwned(out, "database", py.newString(target.database))) return null;
    if (!py.dictSetStringOwned(out, "has_password", c.PyBool_FromLong(@intFromBool(target.password != null)))) return null;
    if (!py.dictSetStringOwned(out, "sslmode", py.newString(cfg.mode.text()))) return null;
    if (!py.dictSetStringOwned(out, "sslnegotiation", py.newString(if (cfg.negotiation == .direct) "direct" else "postgres"))) return null;
    if (!py.dictSetStringOwned(out, "sslrootcert", optStr(cfg.rootcert))) return null;
    if (!py.dictSetStringOwned(out, "sslcert", optStr(cfg.cert))) return null;
    if (!py.dictSetStringOwned(out, "sslkey", optStr(cfg.key))) return null;
    if (!py.dictSetStringOwned(out, "sslcrl", optStr(cfg.crl))) return null;
    if (!py.dictSetStringOwned(out, "sslcrldir", optStr(cfg.crldir))) return null;
    if (!py.dictSetStringOwned(out, "sslsni", c.PyBool_FromLong(@intFromBool(cfg.sni)))) return null;
    if (!py.dictSetStringOwned(out, "channel_binding", py.newString(@tagName(cfg.channel_binding)))) return null;
    if (!py.dictSetStringOwned(out, "gssencmode", py.newString(target.gss.enc_mode.text()))) return null;
    if (!py.dictSetStringOwned(out, "krbsrvname", py.newString(target.gss.srvname))) return null;
    if (!py.dictSetStringOwned(out, "gssdelegation", c.PyBool_FromLong(@intFromBool(target.gss.delegation)))) return null;
    if (!py.dictSetStringOwned(out, "target_session_attrs", py.newString(sessionAttrsText(target.target_session_attrs)))) return null;
    if (!py.dictSetStringOwned(out, "load_balance_hosts", py.newString(@tagName(target.load_balance_hosts)))) return null;
    if (!py.dictSetStringOwned(out, "service", optStr(target.service))) return null;
    if (!py.dictSetStringOwned(out, "passfile", optStr(target.passfile))) return null;
    const settings = c.PyDict_New() orelse return null;
    if (!py.dictSetStringOwned(out, "settings", settings)) return null;
    var it = target.params.iterator();
    while (it.next()) |entry| {
        const key = py.newString(entry.key_ptr.*) orelse return null;
        defer c.Py_DecRef(key);
        if (!py.dictSetOwned(settings, key, py.newString(entry.value_ptr.*))) return null;
    }
    return true;
}

/// _dsn_parameters() -> tuple[str, ...]: every connection parameter the URL
/// parser honours (`dsn.SUPPORTED_PARAMETERS`), so the Python helper that
/// merges parameters into a URL refuses the same names this parser does.
pub fn db_dsn_parameters(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const names = conn_url.SUPPORTED_PARAMETERS;
    const out = py.newTuple(names.len) orelse return null;
    for (names, 0..) |name, i| {
        const s = py.newString(name) orelse {
            c.Py_DecRef(out);
            return null;
        };
        // checked: i is below names.len, the tuple's own length.
        _ = c.PyTuple_SetItem(out, @intCast(i), s);
    }
    return out;
}

/// _tls_version() -> str: the OpenSSL the driver's TLS is linked against.
pub fn db_tls_version(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return py.newString(pg.tls.versionText());
}

// Python C API: _db_set_active_handle(handle) — set which pool handle the Zig server uses.
// Allows Python to pre-create a pool via _db_configure and share it with the Zig server,
// instead of the server creating its own separate pool.
pub fn db_set_active_handle(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;

    if (retainPoolByHandle(@intCast(handle))) |pool| {
        defer pool.unref();
        @atomicStore(i64, &active_pool_handle, @intCast(handle), .release);
        trace("db_set_active_handle: handle={d} pool={x}", .{ handle, @intFromPtr(pool) });
    }

    return py.pyNone();
}

// Python C API: _db_close_pool(handle) — close a specific pool without affecting others
pub fn db_close_pool(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;

    // Detach the pool from the registry under the mutex, then drop the
    // registry's strong reference OUTSIDE it. Teardown (pool.deinit) runs
    // when the LAST reference drops — which may be right here (nothing in
    // flight), or later on whichever thread returns the final checked-out
    // connection. In-flight operations on other threads are safe either way:
    //   * ops that already resolved the pool hold a reference (transient or
    //     checkout), so the memory stays alive until they finish;
    //   * ops that resolve AFTER this detach find no registry entry and fail
    //     with a clean "no pool" error.
    // Pinned slots are NOT force-cleared here: their owners drop them through
    // the normal release path, which now outlives the close safely. (The old
    // force-clear raced with a concurrent acquire claiming a slot between the
    // scan and deinit — that release then touched freed pool memory.)
    //
    // The detach advances the entry's generation, so this handle — and every
    // copy of it Python still holds — names nothing from here on, even once
    // the index holds a new pool; a stale handle (a second close) detaches
    // nothing and leaves that new pool alone.
    var closing: ?*pg.Pool = null;
    {
        pool_registry_mutex.lock();
        defer pool_registry_mutex.unlock();
        if (registryDetachLocked(handle)) |pool| {
            if (@atomicLoad(i64, &active_pool_handle, .acquire) == handle) @atomicStore(i64, &active_pool_handle, -1, .release);
            closing = pool;
        }
    }
    if (closing) |pool| {
        trace("db_close_pool: handle={d} pool={x} pool_count={d}", .{ handle, @intFromPtr(pool), registeredPoolCount() });
        // Closing, and every thread already waiting in the pool's acquire is
        // woken to leave with PoolClosed now, not at its acquire deadline. The
        // registry's reference, still held, keeps the pool alive for this.
        // Outside the registry lock: it takes the pool's own lock.
        pool.markClosing();
        // Reclaim idle thread-owned connections so they don't pin the pool
        // alive; busy ones are released lazily by their owners (see
        // reapIdleThreadSlotsForPool).
        reapIdleThreadSlotsForPool(handle);
        pool.unref();
    }
    return py.pyNone();
}

/// _db_pipeline(pool_handle, queries_list) → list[list[tuple]]
/// Execute N queries in a single pipeline (one network round-trip for all).
/// queries_list = [sql1, sql2, ...] (simple queries with params already bound)
/// Returns: list of result lists, each result list contains tuples of column values.
pub fn db_pipeline(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var queries_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lO", &pool_handle, &queries_obj) == 0) return null;

    const queries_list = queries_obj orelse return null;
    const n_queries = c.PySequence_Size(queries_list);
    if (n_queries < 0) {
        py.setError("Pipeline queries must be a list", .{});
        return null;
    }
    if (n_queries == 0) {
        return c.PyList_New(0);
    }

    // Extract SQL strings from Python list
    const n: usize = @intCast(n_queries);
    const pipeline_queries = allocator.alloc(pg.Conn.PipelineQuery, n) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer allocator.free(pipeline_queries);

    // Keep Python string references alive during the call
    const py_strs = allocator.alloc(?*c.PyObject, n) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer {
        for (py_strs) |ps| if (ps) |p| c.Py_DecRef(p);
        allocator.free(py_strs);
    }

    for (0..n) |i| {
        const item = c.PySequence_GetItem(queries_list, @intCast(i)) orelse {
            py.setError("Failed to get query at index {d}", .{i});
            return null;
        };
        py_strs[i] = item;

        if (c.PyUnicode_Check(item) != 0) {
            if (c.PyUnicode_AsUTF8(item)) |s| {
                pipeline_queries[i] = .{ .sql = std.mem.span(s) };
            } else {
                py.setError("Failed to encode query {d} as UTF-8", .{i});
                return null;
            }
        } else {
            py.setError("Pipeline query {d} must be a string", .{i});
            return null;
        }
    }

    // Acquire connection
    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("Database connection unavailable for pipeline");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Execute pipeline. A failure of the whole exchange (the socket, a
    // cancel, a malformed reply) raises with its client SQLSTATE, as any
    // statement's does.
    var pipeline_result = conn.pipeline(pipeline_queries) catch |err| {
        // A server error an earlier query of this pipeline recorded is not
        // this failure's: the exchange itself broke.
        conn.clearErr();
        pg.types.noteFailure(err);
        setPgError(conn, "Pipeline failed", pipeline_queries[0].sql);
        return null;
    };
    defer pipeline_result.deinit();

    // A query the server refused raises with the server's SQLSTATE and words.
    // It used to answer an empty list in that query's place -- the same value
    // as a query that matched no rows, so a failure read as "nothing there".
    // Each query is its own statement: outside a transaction the others still
    // ran (and committed), inside one the server refused every later one too.
    for (pipeline_result.results, 0..) |*entry, qi| {
        if (!entry.failed) continue;
        const said = entry.err orelse "the server's message was lost to memory pressure";
        const sql = pipeline_queries[qi].sql;
        py.setDbErrorWithMessage(&entry.err_code, "", said, "Pipeline query {d} of {d} failed: {s} [SQL: {s}]", .{
            qi + 1,
            n,
            said,
            sql[0..@min(sql.len, 200)],
        });
        return null;
    }

    // Build Python result: list of lists of tuples
    const py_results = py.newList(n) orelse return null;

    for (pipeline_result.results, 0..) |*entry, qi| {
        const n_rows = entry.rows.len;
        const py_query_result = py.newList(n_rows) orelse {
            c.Py_DecRef(py_results);
            return null;
        };

        for (entry.rows, 0..) |row_vals, ri| {
            const n_cols = row_vals.len;
            // Both lists were created at their full length, so a row or a column
            // that cannot be built leaves a NULL where a Python value belongs.
            // Every failure below therefore ends the whole pipeline call.
            const py_tuple = c.PyTuple_New(@intCast(n_cols)) orelse {
                c.Py_DecRef(py_query_result);
                c.Py_DecRef(py_results);
                return null;
            };

            for (row_vals, 0..) |val, ci| {
                const py_val: ?*c.PyObject = if (val.is_null)
                    py.pyNone()
                else if (ci < entry.column_oids.len) switch (convertTextValue(entry.column_oids[ci], val.data)) {
                    // A pipeline runs simple queries, so every value arrives in
                    // text format: an OID with no arm is handed back as the
                    // text itself, and only an arm that TRIED and could not is
                    // a failure. Collapsing the two was how a decoder's
                    // exception ended up pending behind a raw string.
                    .decoded => |obj| obj,
                    .unmodeled => py.newString(val.data),
                    .failed => null,
                } else py.newString(val.data);
                const value = py_val orelse {
                    c.Py_DecRef(py_tuple);
                    c.Py_DecRef(py_query_result);
                    c.Py_DecRef(py_results);
                    const oid = if (ci < entry.column_oids.len) entry.column_oids[ci] else 0;
                    return raiseDecodeFailure(&.{}, ci, oid);
                };
                // checked: ci runs below n_cols, the length the tuple was created with.
                _ = c.PyTuple_SetItem(py_tuple, @intCast(ci), value);
            }

            // checked: ri runs below n_rows, the length the list was created with.
            _ = c.PyList_SetItem(py_query_result, @intCast(ri), py_tuple);
        }

        _ = c.PyList_SetItem(py_results, @intCast(qi), py_query_result);
    }

    return py_results;
}

/// What a text-format decode answered. `unmodeled` and `failed` are the two
/// halves of what used to be one null: an OID this table has no arm for, which
/// the caller renders as its own text, and an arm that tried and could not,
/// which is the column's failure and carries the exception saying why.
const TextValue = union(enum) {
    decoded: *c.PyObject,
    unmodeled,
    failed,
};

/// Convert a text-format PostgreSQL value to a Python object based on OID.
fn convertTextValue(oid: i32, data: []const u8) TextValue {
    const obj: ?*c.PyObject = switch (oid) {
        // int2, int4, int8 — parse text integer
        21, 23, 20 => blk: {
            const val = std.fmt.parseInt(i64, data, 10) catch break :blk null;
            break :blk py.newInt(val);
        },
        // float4, float8
        700, 701 => blk: {
            const val = std.fmt.parseFloat(f64, data) catch break :blk null;
            break :blk c.PyFloat_FromDouble(val);
        },
        // bool
        16 => if (data.len > 0 and data[0] == 't') py.pyTrue() else py.pyFalse(),
        // text, varchar, name, char, bpchar — already text
        25, 1043, 19, 18, 1042 => py.newString(data),
        // json, jsonb — parse JSON
        114, 3802 => json_parser.jsonToPython(data),
        // Everything else — no arm here; the caller hands back the text.
        else => return .unmodeled,
    };
    return if (obj) |o| .{ .decoded = o } else .failed;
}

/// PostgreSQL's per-relation column ceiling. A result set cannot carry more
/// columns than that, and the Bind message states the count as an i16, so it
/// is also the bound on how many OIDs one `_db_result_formats` call answers.
const MAX_RESULT_FORMAT_OIDS: usize = 1664;

/// _db_result_formats(oids) → list of per-column result format codes.
///
/// 0 is text, 1 is binary. Each type the driver knows declares the format it
/// wants its values sent in, and that declaration reaches the server only
/// through the tail of the Bind message; this reads the codes back out of a
/// Bind tail built by the very function every query uses. Without it the
/// choice was invisible from Python, and a selection that silently matched
/// nothing looked exactly like a selection that worked.
pub fn db_result_formats(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var seq_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &seq_obj) == 0) return null;
    const seq = seq_obj orelse return null;

    const size = c.PySequence_Size(seq);
    if (size < 0) {
        if (c.PyErr_Occurred() != null) c.PyErr_Clear();
        py.setValueError("result formats: expected a sequence of type OIDs", .{});
        return null;
    }
    // checked: the branch above returns for a negative size, so this is a non-negative
    // Py_ssize_t and converts exactly to a usize.
    const count: usize = @intCast(size);
    if (count > MAX_RESULT_FORMAT_OIDS) {
        py.setValueError(
            "result formats: {d} OIDs, past the {d} columns a PostgreSQL result can have",
            .{ count, MAX_RESULT_FORMAT_OIDS },
        );
        return null;
    }

    // bounded: MAX_RESULT_FORMAT_OIDS entries each, and a longer sequence was refused above.
    var oids_stack: [MAX_RESULT_FORMAT_OIDS]i32 = undefined;
    // bounded: MAX_RESULT_FORMAT_OIDS entries each, and a longer sequence was refused above.
    var formats_stack: [MAX_RESULT_FORMAT_OIDS]u8 = undefined;
    const oids = oids_stack[0..count];
    const formats = formats_stack[0..count];

    for (0..count) |i| {
        // checked: the loop index is below the sequence length PySequence_Size reported,
        // which is already a Py_ssize_t.
        const item = c.PySequence_GetItem(seq, @intCast(i)) orelse return null;
        defer c.Py_DecRef(item);
        if (c.PyLong_Check(item) == 0) {
            py.setValueError("result formats: entry {d} is not an int", .{i});
            return null;
        }
        const raw = c.PyLong_AsLongLong(item);
        if (c.PyErr_Occurred() != null) {
            c.PyErr_Clear();
            py.setValueError("result formats: entry {d} is outside the range of a type OID", .{i});
            return null;
        }
        if (raw > std.math.maxInt(i32) or raw < std.math.minInt(i32)) {
            py.setValueError("result formats: entry {d} is outside the range of a type OID", .{i});
            return null;
        }
        // checked: the branch above refused anything outside the i32 range.
        oids[i] = @intCast(raw);
    }

    pg.types.resultFormatCodes(allocator, oids, formats) catch {
        py.setError("result formats: out of memory building the bind message", .{});
        return null;
    };

    const list = py.newList(count) orelse return null;
    for (0..count) |i| {
        const val = py.newInt(@intCast(formats[i])) orelse {
            c.Py_DecRef(list);
            return null;
        };
        // checked: the loop index is below the length PyList_New was given.
        if (c.PyList_SetItem(list, @intCast(i), val) != 0) {
            c.Py_DecRef(list);
            return null;
        }
    }
    return list;
}

/// _db_set_tcp_keepalive(enabled, idle_s, interval_s, count, user_timeout_ms)
///
/// The TCP keepalive every database socket opened after this call carries
/// (pool connections, their replacements, LISTEN connections). Published from
/// the settings by `hyperdjango.dbsocket.publish_db_socket_settings`; a value
/// outside what every supported kernel accepts is refused with ValueError, and
/// nothing is changed.
pub fn db_set_tcp_keepalive(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    if (!applyKeepaliveTuple(args orelse return null)) return null;
    return py.pyNone();
}

/// Validate and apply `(enabled, idle_s, interval_s, count, user_timeout_ms)`.
/// A value outside what every supported kernel accepts is a ValueError naming
/// it, and the previous value stays in place.
fn applyKeepaliveTuple(args: *c.PyObject) bool {
    var enabled: c_int = 1;
    var idle_s: c_longlong = 0;
    var interval_s: c_longlong = 0;
    var count: c_longlong = 0;
    var user_timeout_ms: c_longlong = 0;
    if (c.PyArg_ParseTuple(args, "pLLLL", &enabled, &idle_s, &interval_s, &count, &user_timeout_ms) == 0) return false;
    const in_u32 = struct {
        fn f(v: c_longlong) ?u32 {
            if (v < 0 or v > std.math.maxInt(u32)) return null;
            // checked: the line above keeps v inside u32.
            return @intCast(v);
        }
    }.f;
    const k: pg.stream.TcpKeepalive = .{
        .enabled = enabled != 0,
        .idle_s = in_u32(idle_s) orelse 0,
        .interval_s = in_u32(interval_s) orelse 0,
        .count = in_u32(count) orelse 0,
        .user_timeout_ms = in_u32(user_timeout_ms) orelse std.math.maxInt(u32),
    };
    if (k.invalid()) |why| {
        py.setValueError("database TCP keepalive: {s} (idle={d} interval={d} count={d} user_timeout_ms={d})", .{ why, idle_s, interval_s, count, user_timeout_ms });
        return false;
    }
    pg.stream.setKeepalive(k);
    return true;
}

/// `hyperdjango.dbsocket.native_socket_settings`, resolved once and kept.
/// Published with a CAS so two threads opening their first pool at once keep
/// one function object and drop the other.
var socket_settings_fn: std.atomic.Value(?*c.PyObject) = .init(null);

/// The cache installer for `hyperdjango.dbsocket.native_socket_settings`, like
/// the other `ensure*` installers in this file: the module is imported once,
/// the function kept for the life of the process, and a thread that loses the
/// publish CAS drops its copy. Null with the Python error set on failure.
// attr-name: once: resolved a single time and kept for the process.
fn ensureSocketSettingsFn() ?*c.PyObject {
    if (socket_settings_fn.load(.acquire)) |f| return f;
    const module = c.PyImport_ImportModule("hyperdjango.dbsocket") orelse return null;
    defer c.Py_DecRef(module);
    const f = c.PyObject_GetAttrString(module, "native_socket_settings") orelse return null;
    if (socket_settings_fn.cmpxchgStrong(null, f, .acq_rel, .acquire)) |winner| {
        c.Py_DecRef(f);
        return winner.?;
    }
    return f;
}

/// Pull the database transport settings into the driver — the ONE place they
/// enter it. Every Python entry point that opens database sockets
/// (`_db_configure` for a pool, `_db_listen` for a LISTEN connection) calls
/// this first, so the values the settings resolve to at that moment (Django
/// settings, a HYPER_* variable, .env, a test override) reach every socket the
/// open creates, whoever the caller is; no caller has to remember to publish.
/// Sockets already open keep what they were opened with. A connect below the
/// Python layer (the native server's own reconnects, pool replacements) uses
/// the last value pulled, which starts as the settings' shipped defaults.
///
/// Called with an attached thread state; a failure (the module cannot be
/// imported, a setting is refused) leaves the Python error set and fails the
/// open, exactly as a refused value would.
fn pullSocketSettings() bool {
    const func = ensureSocketSettingsFn() orelse return false;
    const values = c.PyObject_CallNoArgs(func) orelse return false;
    defer c.Py_DecRef(values);
    return applyKeepaliveTuple(values);
}

/// The widest acquire wait a pool may be configured with: an hour, the
/// `DB_POOL_ACQUIRE_TIMEOUT_MS` setting's own ceiling.
const POOL_ACQUIRE_TIMEOUT_MAX_MS: u32 = 3_600_000;

/// `hyperdjango.dbsocket.native_pool_acquire_timeout_ms`, resolved once and
/// kept, published like `socket_settings_fn`.
var pool_acquire_timeout_fn: std.atomic.Value(?*c.PyObject) = .init(null);

// attr-name: once: resolved a single time and kept for the process.
fn ensurePoolAcquireTimeoutFn() ?*c.PyObject {
    if (pool_acquire_timeout_fn.load(.acquire)) |f| return f;
    const module = c.PyImport_ImportModule("hyperdjango.dbsocket") orelse return null;
    defer c.Py_DecRef(module);
    const f = c.PyObject_GetAttrString(module, "native_pool_acquire_timeout_ms") orelse return null;
    if (pool_acquire_timeout_fn.cmpxchgStrong(null, f, .acq_rel, .acquire)) |winner| {
        c.Py_DecRef(f);
        return winner.?;
    }
    return f;
}

/// The acquire wait a pool opened now is configured with, pulled from the
/// settings (`DB_POOL_ACQUIRE_TIMEOUT_MS`) the way the transport settings are:
/// the one route the value takes into the driver, whoever opens the pool. A
/// value outside 1..POOL_ACQUIRE_TIMEOUT_MAX_MS is a ValueError naming it —
/// zero would read as "never wait" to one reader and "wait forever" to
/// another, and the driver means neither. Null with the Python error set.
fn pullPoolAcquireTimeoutMs() ?u32 {
    const func = ensurePoolAcquireTimeoutFn() orelse return null;
    const value = c.PyObject_CallNoArgs(func) orelse return null;
    defer c.Py_DecRef(value);
    const ms = c.PyLong_AsLongLong(value);
    if (ms == -1 and c.PyErr_Occurred() != null) return null;
    if (ms < 1 or ms > POOL_ACQUIRE_TIMEOUT_MAX_MS) {
        py.setValueError("DB_POOL_ACQUIRE_TIMEOUT_MS must be 1..{d}, got {d}", .{ POOL_ACQUIRE_TIMEOUT_MAX_MS, ms });
        return null;
    }
    // checked: the line above keeps ms inside 1..POOL_ACQUIRE_TIMEOUT_MAX_MS.
    return @intCast(ms);
}

/// _db_tcp_keepalive() → {enabled, idle_s, interval_s, count, user_timeout_ms}
/// — the keepalive the next database connect applies, read from the native
/// side so a caller can compare it with the settings it published.
pub fn db_tcp_keepalive(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const k = pg.stream.currentKeepalive();
    const d = c.PyDict_New() orelse return null;
    // bounded: the five fields of TcpKeepalive, written out here; no input sizes it.
    const fields = [_]struct { name: [*:0]const u8, value: ?*c.PyObject }{
        .{ .name = "enabled", .value = c.PyBool_FromLong(@intFromBool(k.enabled)) },
        .{ .name = "idle_s", .value = py.newInt(k.idle_s) },
        .{ .name = "interval_s", .value = py.newInt(k.interval_s) },
        .{ .name = "count", .value = py.newInt(k.count) },
        .{ .name = "user_timeout_ms", .value = py.newInt(k.user_timeout_ms) },
    };
    var failed = false;
    for (fields) |f| {
        const v = f.value orelse {
            failed = true;
            continue;
        };
        if (!py.dictSetCStr(d, f.name, v)) failed = true;
        c.Py_DecRef(v);
    }
    if (failed) {
        c.Py_DecRef(d);
        return null;
    }
    return d;
}

/// _db_pool_stats(pool_handle) → dict with pool statistics.
/// Returns: {total, available, in_use, missing, thread_owned, registry_index, generation, pools_registered, active_handle}
pub fn db_pool_stats(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "l", &pool_handle) == 0) return null;

    const py_dict = c.PyDict_New() orelse return null;
    // Every value below is a NEW reference and PyDict_SetItemString takes its
    // own, so each goes through dictSetStringOwned, which drops the caller's.
    // Set inline, each field leaked one int per call, and the telemetry pool
    // sampler calls this every drain tick.
    if (!fillPoolStats(py_dict, pool_handle)) {
        c.Py_DecRef(py_dict);
        return null;
    }
    return py_dict;
}

fn fillPoolStats(py_dict: *c.PyObject, pool_handle: c_long) bool {
    // Pool-specific stats
    if (retainPoolByHandle(pool_handle)) |pool| {
        defer pool.unref();
        const stats = pool.stats();
        // Unsigned, as the pool keeps them: no narrowing cast, and a counter
        // past maxInt(i64) is reported rather than trapped on.
        // bounded: the fifteen Stats fields, written out here; no input sizes it.
        const fields = [_]struct { name: [*:0]const u8, value: u64 }{
            .{ .name = "total", .value = stats.size },
            .{ .name = "available", .value = stats.available },
            .{ .name = "in_use", .value = stats.in_use },
            .{ .name = "missing", .value = stats.missing },
            // Contention instrumentation — the pool's acquire/wait counters,
            // so Python can sample them to build queue-depth histograms.
            .{ .name = "waiters", .value = stats.waiters },
            .{ .name = "max_waiters", .value = stats.max_waiters },
            .{ .name = "wait_count", .value = stats.wait_count },
            .{ .name = "wait_total_ns", .value = stats.wait_total_ns },
            .{ .name = "wait_max_ns", .value = stats.wait_max_ns },
            .{ .name = "acquire_count", .value = stats.acquire_count },
            .{ .name = "timeout_count", .value = stats.timeout_count },
            .{ .name = "closed_count", .value = stats.closed_count },
            // Releases refused because their lease was not the checkout's.
            .{ .name = "stale_release_count", .value = stats.stale_release_count },
            // The pool's two budgets, as it holds them: the wait for a free
            // connection and the connect.
            .{ .name = "acquire_timeout_ms", .value = stats.acquire_timeout_ms },
            .{ .name = "connect_timeout_ms", .value = stats.connect_timeout_ms },
        };
        for (fields) |f| {
            if (!py.dictSetStringOwned(py_dict, f.name, c.PyLong_FromUnsignedLongLong(f.value))) return false;
        }

        // Count thread-owned slots for this pool
        var thread_owned: i64 = 0;
        for (&thread_slots) |*slot| {
            if (slot.owner_tid.load(.acquire) != 0 and slot.pool_handle.load(.acquire) == pool_handle) {
                thread_owned += 1;
            }
        }
        if (!py.dictSetStringOwned(py_dict, "thread_owned", py.newInt(thread_owned))) return false;

        // Where the handle lives in the registry and the generation it was
        // issued under: a pool opened after another closed can take the same
        // index, and only the generation tells their handles apart.
        // checked: retainPoolByHandle answered, so the handle decodes.
        const ref = poolRefOf(pool_handle).?;
        if (!py.dictSetStringOwned(py_dict, "registry_index", c.PyLong_FromUnsignedLongLong(ref.index))) return false;
        if (!py.dictSetStringOwned(py_dict, "generation", c.PyLong_FromUnsignedLongLong(ref.gen))) return false;

        // Database name
        if (pool._opts.auth.database) |db_name| {
            if (!py.dictSetStringOwned(py_dict, "database", py.newString(db_name))) return false;
        }

        // The schema this pool's connections live in, read back from the
        // startup parameters the POOL holds rather than from whatever
        // Python remembers passing — so a caller can tell a pool that was
        // given a search path from one that silently was not. Empty means
        // the server's own default.
        const configured_path: []const u8 = if (pool._opts.auth.startup_parameters) |sp|
            sp.get("search_path") orelse ""
        else
            "";
        if (!py.dictSetStringOwned(py_dict, "search_path", py.newString(configured_path))) return false;

        // How the pool's newest connection is carried, and which host of the
        // target it reached: a failover list's current primary, whether
        // the session is TLS (and which protocol version) or GSS-encrypted.
        const last = pool.lastConnect();
        // bounded: 160 bytes -- the host label is cut at 140 bytes plus ":<port>".
        var host_buf: [160]u8 = undefined;
        const host_text: []const u8 = if (!last.opened) "" else blk: {
            const hosts = pool._opts.connect.hosts;
            if (last.host_index >= hosts.len) break :blk "";
            const h = hosts[last.host_index];
            const name = if (h.host.len > 0) h.host else (h.hostaddr orelse "");
            if (name.len > 0 and name[0] == '/') break :blk name;
            break :blk std.mem.print(&host_buf, "{s}:{d}", .{ name[0..@min(name.len, 140)], h.port }) catch name;
        };
        if (!py.dictSetStringOwned(py_dict, "host", py.newString(host_text))) return false;
        if (!py.dictSetStringOwned(py_dict, "tls", py.newInt(@intFromBool(last.tls)))) return false;
        if (!py.dictSetStringOwned(py_dict, "tls_version", py.newString(last.tlsVersion()))) return false;
        if (!py.dictSetStringOwned(py_dict, "gss", py.newInt(@intFromBool(last.gss)))) return false;
    }

    // Global stats
    if (!py.dictSetStringOwned(py_dict, "pools_registered", py.newInt(@intCast(registeredPoolCount())))) return false;
    return py.dictSetStringOwned(py_dict, "active_handle", py.newInt(@atomicLoad(i64, &active_pool_handle, .acquire)));
}

// Python C API: _db_driver_stats() -> {"connect_failures": {reason: n},
// "connections_replaced": {reason: n}} -- the process's cumulative counts
// (pg/metrics.zig), sampled into the platform's counters.
pub fn db_driver_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const out = c.PyDict_New() orelse return null;
    const failures = c.PyDict_New() orelse {
        c.Py_DecRef(out);
        return null;
    };
    const replaced = c.PyDict_New() orelse {
        c.Py_DecRef(out);
        c.Py_DecRef(failures);
        return null;
    };
    if (!py.dictSetStringOwned(out, "connect_failures", failures)) {
        c.Py_DecRef(out);
        c.Py_DecRef(replaced);
        return null;
    }
    if (!py.dictSetStringOwned(out, "connections_replaced", replaced)) {
        c.Py_DecRef(out);
        return null;
    }
    const failure_info = @typeInfo(pg.metrics.ConnectFailure).@"enum";
    inline for (failure_info.field_names, failure_info.field_values) |name, value| {
        const reason: pg.metrics.ConnectFailure = @fromBackingInt(value);
        if (!py.dictSetStringOwned(failures, name, c.PyLong_FromUnsignedLongLong(pg.metrics.connectFailures(reason)))) {
            c.Py_DecRef(out);
            return null;
        }
    }
    const replaced_info = @typeInfo(pg.metrics.Replacement).@"enum";
    inline for (replaced_info.field_names, replaced_info.field_values) |name, value| {
        const reason: pg.metrics.Replacement = @fromBackingInt(value);
        if (!py.dictSetStringOwned(replaced, name, c.PyLong_FromUnsignedLongLong(pg.metrics.connectionsReplaced(reason)))) {
            c.Py_DecRef(out);
            return null;
        }
    }
    return out;
}

// Python C API: _db_take_driver_notes() -> (list[str], dropped) -- the notes
// the driver recorded (a handshake that gave up, a server that refused a
// session), oldest first, and how many were overwritten unread; the ring is
// emptied. The Python side writes them through the platform's logger.
pub fn db_take_driver_notes(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var taken: [pg.metrics.NOTES_MAX]pg.metrics.Note = undefined;
    const got = pg.metrics.takeNotes(&taken);
    const list = py.newList(got.count) orelse return null;
    for (taken[0..got.count], 0..) |*entry, i| {
        const text = py.newString(entry.slice()) orelse {
            c.Py_DecRef(list);
            return null;
        };
        // bounded: i < got.count <= NOTES_MAX (64); PyList_SetItem steals text.
        _ = c.PyList_SetItem(list, @intCast(i), text);
    }
    const dropped = c.PyLong_FromUnsignedLongLong(got.dropped) orelse {
        c.Py_DecRef(list);
        return null;
    };
    // PyTuple_Pack takes references of its own: ours go either way.
    const pair = c.PyTuple_Pack(2, list, dropped);
    c.Py_DecRef(list);
    c.Py_DecRef(dropped);
    return pair;
}

/// The per-host outcomes of this thread's last failed multi-host connect, as
/// one clause for a connect error ("; hosts: db1:5432 ConnectionRefused;
/// db2:5432 not read-write"), written into `buf`; "" when the connect tried
/// one host. Hosts are names from the connection string's host list (no
/// credential is ever part of one), cut at their stored length.
fn hostOutcomesClause(buf: []u8) []const u8 {
    const outcomes = pg.takeHostOutcomes() orelse return "";
    var w: std.Io.Writer = .fixed(buf);
    w.writeAll("; hosts: ") catch return "";
    for (outcomes.reported(), 0..) |*entry, i| {
        if (i > 0) w.writeAll("; ") catch break;
        if (entry.unix) {
            w.print("{s} (socket)", .{entry.host()}) catch break;
        } else {
            w.print("{s}:{d}", .{ entry.host(), entry.port }) catch break;
        }
        if (entry.err == error.WrongSessionType) {
            w.print(" not {s}", .{sessionAttrsText(entry.want)}) catch break;
        } else {
            w.print(" {s}", .{@errorName(entry.err)}) catch break;
        }
    }
    if (outcomes.count > pg.HostOutcomes.MAX) {
        w.print("; and {d} more", .{outcomes.count - pg.HostOutcomes.MAX}) catch {};
    }
    return w.buffered();
}

// Python C API: _db_release_thread_conn(pool_handle)
// Release the current thread's owned connection back to the pool.
// Called when a Django connection is closed or when switching pools.
pub fn db_release_thread_conn(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;
    const tid = std.Thread.getCurrentId();
    releaseThreadSlot(tid, handle);
    return py.pyNone();
}

// Python C API: _db_mark_per_op_thread() — mark THIS thread as a per-op thread
// so it acquires/releases a pool connection per op instead of pinning one
// (see `per_op_thread`). Called once per thread, before it runs anything, by
// hyperdjango.threadstart (platform_thread, and ContextIsolatingExecutor's
// initializer).
pub fn db_mark_per_op_thread(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    per_op_thread = true;
    return py.pyNone();
}

// Python C API: _db_thread_holds_conn(pool_handle) — whether every statement
// THIS thread sends on the pool lands on one connection: the thread owns a slot
// for the pool, claiming a free one now when this is its first touch. False on
// a per-op thread, and on a thread that found every one of the
// MAX_THREAD_SLOTS slots taken (a server with more worker threads than slots):
// its statements each take a pool connection and give it back, so a
// transaction on the pool handle would BEGIN on one connection and send its
// next statement on another -- autocommitted, its advisory locks released at
// once, a savepoint refused "can only be used in transaction blocks" (the
// HyperPager soak at 64 worker threads per replica). Asked by
// Database.transaction() and hold_connection() before they rely on the
// thread's connection; when False they take a dedicated pinned connection.
pub fn db_thread_holds_conn(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;
    if (per_op_thread) return py.pyFalse();
    if (threadOwnsSlot(handle)) return py.pyTrue();
    // This thread's first touch of the pool: the acquire claims a slot when
    // one is free. Nothing is sent; the connection goes back as it came.
    const acq = acquireConnByHandleFor(handle) orelse {
        setNoConnError("Database connection unavailable");
        return null;
    };
    const owned = acq.slot != null;
    if (acq.should_release) {
        giveBack(.{ .conn = acq.conn, .lease = acq.lease });
    } else if (acq.slot) |slot| {
        slot.busy.store(false, .release);
    }
    return if (owned) py.pyTrue() else py.pyFalse();
}

/// Why an op cannot be served from these arguments, or null when it can.
/// `select_one` and `delete` address a row by a primary-key column; a
/// `select_list` has no row to address, so a key column or parameter given to
/// it is a contradiction rather than something to ignore; an `insert` binds
/// the columns it names and has nothing to bind without them.
fn routeShapeError(op: DbOp, pk_col: []const u8, pk_param: []const u8, columns: []const u8) ?[]const u8 {
    return switch (op) {
        .select_one, .delete => if (pk_col.len == 0) "this op addresses a row and needs a pk_column" else null,
        .select_list => if (pk_col.len > 0 or pk_param.len > 0)
            "select_list reads a page of rows; it takes no pk_column or pk_param"
        else
            null,
        .insert => if (columns.len == 0) "insert binds the columns it names and needs columns" else null,
        .custom_query, .custom_query_single => null,
    };
}

pub fn db_add_route(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method_c: [*c]const u8 = null;
    var path_c: [*c]const u8 = null;
    var op_c: [*c]const u8 = null;
    var table_c: [*c]const u8 = null;
    var pk_col_c: [*c]const u8 = null;
    var pk_param_c: [*c]const u8 = null;
    var columns_c: [*c]const u8 = null; // comma-separated column names
    // Which pool this route reads from. The caller resolves its `using=` alias
    // to a handle; -1 means "this app has one database", which is the fallback
    // acquireConnByHandle already implements.
    var pool_handle: c_long = -1;

    if (c.PyArg_ParseTuple(args, "sssssssl", &method_c, &path_c, &op_c, &table_c, &pk_col_c, &pk_param_c, &columns_c, &pool_handle) == 0) return null;

    const method_s = std.mem.span(method_c);
    const path_s = std.mem.span(path_c);
    const op_s = std.mem.span(op_c);
    const table_s = std.mem.span(table_c);
    const pk_col_s = std.mem.span(pk_col_c);
    const pk_param_s = std.mem.span(pk_param_c);
    const columns_s = std.mem.span(columns_c);

    const op: DbOp = if (std.mem.eql(u8, op_s, "select_one"))
        .select_one
    else if (std.mem.eql(u8, op_s, "select_list"))
        .select_list
    else if (std.mem.eql(u8, op_s, "insert"))
        .insert
    else if (std.mem.eql(u8, op_s, "delete"))
        .delete
    else if (std.mem.eql(u8, op_s, "custom_query"))
        .custom_query
    else if (std.mem.eql(u8, op_s, "custom_query_single"))
        .custom_query_single
    else {
        py.setError("Invalid db op: {s}", .{op_s});
        return null;
    };

    // Validate table name for CRUD ops (custom queries pass SQL as table)
    if (op != .custom_query and op != .custom_query_single) {
        if (!isValidIdentifier(table_s)) {
            py.setError("Invalid table name: {s}", .{table_s});
            return null;
        }
    }

    if (routeShapeError(op, pk_col_s, pk_param_s, columns_s)) |why| {
        py.setValueError("db route {s} {s}: {s}", .{ method_s, path_s, why });
        return null;
    }

    // A route whose SQL could not be built is refused: an allocation failure
    // is a MemoryError (never a route registered with an empty statement), and
    // a key-column op without its key column — which routeShapeError above
    // already refuses — is named if it ever gets here.
    const entry = buildDbRouteEntry(op, method_s, path_s, table_s, pk_col_s, pk_param_s, columns_s, @intCast(pool_handle)) catch |err| {
        switch (err) {
            error.OutOfMemory => py.setMemoryError("out of memory building db route: {s} {s}", .{ method_s, path_s }),
            error.MissingPkColumn => py.setValueError("db route {s} {s}: {s} needs a key column", .{ method_s, path_s, op_s }),
            else => py.setError("db route {s} {s}: {}", .{ method_s, path_s, err }),
        }
        return null;
    };

    const key = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        entry.deinit();
        py.setMemoryError("out of memory registering db route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    // The server owns the route registry — the trie, the dispatch map, and the
    // exclusive window that keeps a live worker from reading either mid-change.
    // It takes ownership of BOTH the key and the entry on success, and frees the
    // key itself on failure, so only the entry comes back here.
    if (!server.publishDbRoute(method_s, path_s, key, entry)) {
        entry.deinit();
        return null;
    }

    // Logged from the CALL's own arguments, not from the entry: the entry now
    // belongs to the server's registry and a concurrent registration is free to
    // retire it the moment the exclusive window closes.
    std.debug.print("[DB] Registered: {s} {s} -> {s}.{s} ({s})\n", .{ method_s, path_s, table_s, if (pk_col_s.len > 0) pk_col_s else "*", op_s });
    return py.pyNone();
}

// ── _db_query(pool_handle, sql, params_list) → list of tuples ───────────────
// General-purpose SQL query execution for Django's ORM cursor.
// pool_handle selects which pool to acquire a connection from.
// Use -1 to use the legacy global pool (for backward compat with scripts/benchmarks).

// ── Cached plan error detection ────────────────────────────────────────────
//
// When a prepared statement's cached plan becomes stale (DDL changes the
// schema after the statement was prepared), PostgreSQL returns an error
// with one of these SQLSTATE codes. We evict the broken entry from the
// statement cache and retry ONCE with a fresh parse.
//
// Using SQLSTATE codes (precise, locale-independent) instead of substring
// matching on the error message text (fragile, could false-positive on
// unrelated errors containing "cached plan" or miss errors that don't).
//
// Codes checked (from PostgreSQL errcodes-appendix):
//   42P18 — cached plan must not change result type
//   42P01 — undefined_table (table dropped/renamed after prepare)
//   42703 — undefined_column (column dropped/renamed after prepare)
//   0A000 — feature_not_supported (plan cache stale in edge cases)
//   42804 — datatype_mismatch ("column c is of type X but expression is of
//           type Y"): the statement's PARAMETER type OIDs were pinned by
//           PostgreSQL at Parse time and a later ALTER changed the column's
//           type, so the bind describes a type the target no longer has. It is
//           reachable ONLY through a statement that was parsed against an older
//           schema, which makes a single fresh-parse retry the correct response
//           rather than a guess.
//
// Deliberately NOT retried: the value errors the same schema change also
// produces — 22003 (numeric_value_out_of_range) and 22P02
// (invalid_text_representation). Those are overwhelmingly a caller handing a
// value the column genuinely cannot hold, and a retry on every one of them
// would buy a wasted round-trip per bad input to fix a case the DDL-triggered
// cache clear on the Python side already covers for in-process schema changes.

fn isCachedPlanError(err: pg.Error) bool {
    const code = err.code;
    if (code.len < 5) return false;
    return std.mem.eql(u8, code, "42P18") or
        std.mem.eql(u8, code, "42P01") or
        std.mem.eql(u8, code, "42703") or
        std.mem.eql(u8, code, "42804") or
        std.mem.eql(u8, code, "0A000");
}

/// After a statement on `conn` failed: whether it is sent once more with a
/// fresh parse. A cached-plan error forgets the statement's plan either way
/// (its prepared form on this connection, the process's name and column
/// caches), so the next statement that uses the text parses afresh.
///
/// It is re-sent only outside a transaction block. Inside one the failure has
/// already aborted the block (the ReadyForQuery that ended the failed
/// statement said 'E', `_in_block`), so a re-send could only be answered
/// 25P02 "current transaction is aborted" -- and the caller would read that
/// instead of the real error (42P01 for a missing table, 0A000 for a plan
/// another session's ALTER invalidated). The real error stands; the caller's
/// ROLLBACK ends the block as PostgreSQL says. Outside a block the one retry
/// is what makes a deploy's ALTER invisible to running statements.
///
/// And it is re-sent only when the statement never ran (`_bind_completed`
/// false): the server refused its Parse or its Bind -- where a plan another
/// session's DDL invalidated is re-analysed and refused (42804, 42703, 0A000)
/// -- and skipped its Execute. A failure after BindComplete came from running
/// the statement (a trigger or function body naming a dropped table), which a
/// fresh parse does not change; re-sending it would repeat what it did before
/// failing that a rollback does not undo (a sequence's nextval, a session
/// advisory lock). That is what makes the re-send safe for a write
/// (`db_execute`): the statement it repeats never ran, so it wrote nothing.
fn retriesWithFreshParse(conn: *pg.Conn, cache_name: ?[]const u8, sql: []const u8) bool {
    const err = conn.err orelse return false;
    if (!isCachedPlanError(err)) return false;
    trace("cached plan error (SQLSTATE {s}), evicting; in_block={} bind_completed={}", .{ err.code, conn._in_block, conn._bind_completed });
    if (cache_name) |name| conn.stmtCacheEvict(name);
    _ = db_clear_stmt_cache(null, null);
    // Invalidate column metadata caches — the column set may have changed
    // due to ALTER TABLE ADD/DROP COLUMN.
    invalidateColumnCaches(hashSql(sql));
    if (conn._in_block or conn._bind_completed) return false;
    conn.clearErr();
    return true;
}

pub fn db_query(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    var params_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lsO", &pool_handle, &sql_c, &params_obj) == 0) return null;

    const sql = std.mem.span(sql_c);
    trace("db_query: handle={d} sql={s}", .{ pool_handle, sql[0..@min(sql.len, 120)] });

    // Extract params from Python list — stack-first, heap for >64
    var stack_strs: [64]?[]const u8 = undefined;
    // bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to
    // the overflow buffer and then to the heap, both sized from the input - nothing is written
    // past this.
    var stack_bufs: [64][64]u8 = undefined;
    var pbufs = initParamBufs(params_obj, &stack_strs, &stack_bufs) orelse return null;
    defer pbufs.deinit();
    // bounded: 1 KB of inline overflow for parameter text; a value that needs more takes the
    // heap allocation beside it, sized from the value.
    var overflow_stack: [1024]u8 = undefined;
    var overflow_buf: []u8 = &overflow_stack;
    var overflow_pos: usize = 0;
    var overflow_heap: ?[]u8 = null;
    defer if (overflow_heap) |hb| allocator.free(hb);
    var param_count: usize = pbufs.count;
    extractParams(params_obj, pbufs.strs, pbufs.num_bufs, &param_count, &overflow_buf, &overflow_pos, &overflow_heap, &pbufs.sequences, &pbufs.jsonb) orelse return null;

    // Acquire connection — pool or pinned, based on handle
    const acq = acquireConnByHandle(pool_handle) orelse {
        trace("db_query: FAILED acquireConnByHandle handle={d} pool_count={d} sql={s}", .{ pool_handle, registeredPoolCount(), sql[0..@min(sql.len, 60)] });
        setNoConnError("Database connection unavailable. Call _db_configure first.");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Execute query with prepared statement caching.
    // First call: Parse→Describe→Bind→Execute (full round trip).
    // Subsequent calls with same SQL: Bind→Execute only (skips query planning).
    //
    // Self-healing: if query fails with "cached plan must not change result type"
    // (happens after schema changes on other nodes), clear the cache and retry once
    // -- outside a transaction block only (`retriesWithFreshParse`).
    const values = pbufs.strs[0..param_count];
    var prep_buf: PrepNameBuf = undefined;
    const prep_name = getPreparedName(sql, &prep_buf);
    const cache_name: ?[]const u8 = if (prep_name.len > 0) prep_name else null;
    // Inferred Parse-time param type OIDs (fixes `col = ANY(ARRAY[$1,...])`).
    // bounded: 64 inferred parameter OIDs inline; a longer list takes the heap allocation
    // beside it, sized from the list.
    var oid_stack: [64]i32 = undefined;
    var poids = computeParamOids(sql, params_obj, &oid_stack, pbufs.jsonb.positions.items);
    defer poids.deinit();
    trace("db_query: handle={d} cache_name={s} conn={x} sql={s}", .{
        pool_handle,
        if (cache_name) |cn| cn else "(none)",
        @intFromPtr(conn),
        sql[0..@min(sql.len, 80)],
    });
    var result = execWithParams(conn, sql, values, cache_name, poids.oids) orelse retry: {
        if (conn.err) |err| {
            trace("db_query: ERROR code={s} msg={s}", .{ err.code, err.message[0..@min(err.message.len, 120)] });
        }
        if (retriesWithFreshParse(conn, cache_name, sql)) {
            break :retry execWithParams(conn, sql, values, null, poids.oids);
        }
        setPgError(conn, "Query failed", sql);
        return null;
    } orelse {
        setPgError(conn, "Query failed", sql);
        return null;
    };
    defer result.deinit();

    // Build Python list of tuples from result rows.
    // Two-phase: first collect all tuples into a Zig array, then build
    // a pre-sized PyList with PyList_SET_ITEM (no realloc, no bounds check).
    const col_count = result.column_names.len;

    // Phase 1: Collect tuples into a growable array
    var tuple_buf: std.ArrayList(*c.PyObject) = .empty;
    defer tuple_buf.deinit(allocator);
    // Pre-allocate for 64 rows — covers most queries without realloc
    tuple_buf.ensureTotalCapacity(allocator, 64) catch {};

    // Static stack buffer handles the common case (ints, bools, short strings).
    // Only heap-allocates if a value overflows it — once, reused for the rest.
    // bounded: ROW_SCRATCH_BYTES of inline row scratch; a row that needs more takes the heap
    // buffer beside it, doubled from the input until it fits.
    var stack_buf: [ROW_SCRATCH_BYTES]u8 = undefined;
    var heap_buf: ?[]u8 = null;
    defer if (heap_buf) |hb| allocator.free(hb);

    var val_buf: []u8 = &stack_buf;

    while (true) {
        const row = result.next() catch {
            // Mid-stream failure — recover the connection and surface the error
            // instead of returning the partial rows collected so far as success.
            recoverAfterRowError(result, conn);
            for (tuple_buf.items) |t| c.Py_DecRef(t);
            setPgError(conn, "Query failed mid-result", sql);
            return null;
        } orelse break;
        // A row that cannot be held fails the query: skipping it answered the
        // rest as a result one row short.
        const py_tuple = c.PyTuple_New(@intCast(col_count)) orelse {
            for (tuple_buf.items) |t| c.Py_DecRef(t);
            recoverAfterRowError(result, conn);
            return null;
        };
        for (0..col_count) |ci| {
            const py_val = convertColumnValue(&row, ci, &val_buf, &heap_buf) orelse {
                // One column of this row could not be decoded. The rows already
                // built are discarded rather than answered as a short result,
                // and the rest of this result is drained so the connection is
                // left idle instead of desynced.
                c.Py_DecRef(py_tuple);
                for (tuple_buf.items) |t| c.Py_DecRef(t);
                recoverAfterRowError(result, conn);
                // bounded: ci runs below col_count, which is the length of both the
                // column-name list and the row's OID array.
                return raiseDecodeFailure(result.column_names, ci, row.oids[@intCast(ci)]);
            };
            // checked: ci runs below col_count, the length the tuple was created with.
            _ = c.PyTuple_SetItem(py_tuple, @intCast(ci), py_val);
        }
        tuple_buf.append(allocator, py_tuple) catch {
            c.Py_DecRef(py_tuple);
            for (tuple_buf.items) |t| c.Py_DecRef(t);
            recoverAfterRowError(result, conn);
            _ = c.PyErr_NoMemory();
            return null;
        };
    }

    // Phase 2: Build pre-sized PyList with SET_ITEM (no realloc, no bounds check)
    const row_count = tuple_buf.items.len;
    const py_rows = py.newList(row_count) orelse {
        // Cleanup all collected tuples on allocation failure
        for (tuple_buf.items) |t| c.Py_DecRef(t);
        return null;
    };
    for (tuple_buf.items, 0..) |py_tuple, ri| {
        // SET_ITEM steals the reference — no Py_DecRef needed
        c.PyList_SET_ITEM(py_rows, @intCast(ri), py_tuple);
    }

    // Cache column metadata per SQL text hash — repeated queries skip column
    // list construction entirely. Only build once per unique SQL.
    // THREAD SAFETY: column_cache_mutex protects the shared HashMap.
    // last_columns is threadlocal so no lock needed for it.
    const sql_hash = hashSql(sql);
    {
        column_cache_mutex.lockDetaching();
        defer column_cache_mutex.unlock();
        const cache = getColumnCache();
        if (cache.get(sql_hash)) |cached_cols| {
            // Stale-shape guard: check count AND names match.
            // Catches ALTER TABLE ADD/DROP COLUMN AND DROP+CREATE with
            // different columns (same SQL hash, same column count,
            // different column names).
            const cached_len: usize = @intCast(c.PyTuple_Size(cached_cols));
            const names_match = blk: {
                if (cached_len != col_count) break :blk false;
                for (result.column_names, 0..) |name, i| {
                    // A cached column description is a tuple: an item borrowed
                    // from it lives as long as the tuple, which this entry holds.
                    const py_tuple = c.PyTuple_GetItem(cached_cols, @intCast(i));
                    if (py_tuple == null) break :blk false;
                    const py_name = c.PyTuple_GetItem(py_tuple, 0);
                    if (py_name == null) break :blk false;
                    var py_len: c.Py_ssize_t = 0;
                    const py_ptr = c.PyUnicode_AsUTF8AndSize(py_name, &py_len);
                    if (py_ptr == null or @as(usize, @intCast(py_len)) != name.len or
                        !std.mem.eql(u8, py_ptr[0..@intCast(py_len)], name))
                        break :blk false;
                }
                break :blk true;
            };
            if (names_match) {
                // Cache hit — just update this thread's last_columns pointer
                if (last_columns) |old| {
                    if (!module_shutting_down.load(.acquire)) c.Py_DecRef(old);
                }
                c.Py_IncRef(cached_cols);
                last_columns = cached_cols;
            } else {
                // Stale — evict and fall through to rebuild
                c.Py_DecRef(cached_cols);
                _ = cache.remove(sql_hash);
            }
        }
        if (cache.get(sql_hash) == null) {
            // Cache miss — build column list of (name, oid) tuples for cursor.description.
            // A column list that cannot be built fails the query: the rows are
            // complete, but answering them would leave cursor.description
            // describing a different query, and caching a pair with a None name
            // in it would hand that None to every later run of the same SQL.
            const py_cols = buildColumnMetadata(result) orelse {
                clearLastColumns();
                c.Py_DecRef(py_rows);
                return null;
            };
            // Evict all entries when cache is full — column lists are cheap to rebuild.
            if (cache.count() >= COLUMN_CACHE_MAX) {
                trace("column_cache: full ({d} entries), evicting all", .{cache.count()});
                var evict_it = cache.iterator();
                while (evict_it.next()) |entry| {
                    c.Py_DecRef(entry.value_ptr.*);
                }
                cache.clearAndFree();
            }
            // Store in cache (cache owns one ref, last_columns owns another).
            // A put that fails leaves the cache without its entry, so the
            // reference taken for it is handed back.
            c.Py_IncRef(py_cols);
            cache.put(sql_hash, py_cols) catch c.Py_DecRef(py_cols);
            if (last_columns) |old| {
                if (!module_shutting_down.load(.acquire)) c.Py_DecRef(old);
            }
            last_columns = py_cols;
        }
    }

    // If a Python exception was set during type conversion (e.g., importing
    // datetime module failed), we must return NULL — otherwise Python raises
    // SystemError: "returned a result with an exception set".
    if (c.PyErr_Occurred() != null) {
        c.Py_DecRef(py_rows);
        return null;
    }

    return py_rows;
}

// ── _db_query_dicts(pool_handle, sql, params) → list[dict] ──────────────────
// Same as db_query but returns list[dict] directly instead of list[tuple].
// Uses pre-interned column name PyObjects as dict keys — zero per-row string
// allocation. Eliminates the Python-side dict(zip(col_names, row)) overhead.

pub fn db_query_dicts(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    var params_obj: ?*c.PyObject = null;
    // Optional 4th arg: a lock-free query registry handle (from
    // _db_register_query). >=0 selects the hash-free, mutex-free fast path
    // for prepared-statement name + interned dict keys. Omitted / -1 falls
    // back to the shared locked caches.
    var query_handle: c_long = -1;
    if (c.PyArg_ParseTuple(args, "lsO|l", &pool_handle, &sql_c, &params_obj, &query_handle) == 0) return null;

    const sql = std.mem.span(sql_c);
    // Registry handle validation. A handle is only usable if it is (1) within
    // the range that has actually been REGISTERED — not merely < the fixed
    // array size, or a bogus handle would index an uninitialized slot and run
    // the WRONG cached statement — AND (2) tagged with the same SQL hash it was
    // registered under (belt-and-braces against any Python-side handle/SQL
    // desync). On any mismatch we fall back to the shared locked path, which is
    // always correct. The extra hash is lock-free (no mutex, no HashMap) and
    // dwarfed by the query round-trip.
    const use_reg = blk: {
        if (query_handle < 0) break :blk false;
        const idx: usize = @intCast(query_handle);
        if (idx >= registry_count.load(.acquire)) break :blk false;
        break :blk query_registry[idx].sql_hash.load(.monotonic) == hashSql(sql);
    };
    const reg_idx: usize = if (use_reg) @intCast(query_handle) else 0;

    // Extract params (same as db_query)
    var stack_strs: [64]?[]const u8 = undefined;
    // bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to
    // the overflow buffer and then to the heap, both sized from the input - nothing is written
    // past this.
    var stack_bufs: [64][64]u8 = undefined;
    var pbufs = initParamBufs(params_obj, &stack_strs, &stack_bufs) orelse return null;
    defer pbufs.deinit();
    // bounded: 1 KB of inline overflow for parameter text; a value that needs more takes the
    // heap allocation beside it, sized from the value.
    var overflow_stack: [1024]u8 = undefined;
    var overflow_buf: []u8 = &overflow_stack;
    var overflow_pos: usize = 0;
    var overflow_heap: ?[]u8 = null;
    defer if (overflow_heap) |hb| allocator.free(hb);
    var param_count: usize = pbufs.count;
    extractParams(params_obj, pbufs.strs, pbufs.num_bufs, &param_count, &overflow_buf, &overflow_pos, &overflow_heap, &pbufs.sequences, &pbufs.jsonb) orelse return null;

    // Acquire connection
    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("Database connection unavailable");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Execute query (same as db_query — with retry on cached plan error).
    // Registry handle → lock-free, hash-free prepared-name lookup.
    const values = pbufs.strs[0..param_count];
    var prep_buf: PrepNameBuf = undefined;
    const prep_name: []const u8 = if (use_reg) (regGetPrepName(reg_idx) orelse "") else getPreparedName(sql, &prep_buf);
    const cache_name: ?[]const u8 = if (prep_name.len > 0) prep_name else null;
    // Inferred Parse-time param type OIDs (fixes `col = ANY(ARRAY[$1,...])`).
    // bounded: 64 inferred parameter OIDs inline; a longer list takes the heap allocation
    // beside it, sized from the list.
    var oid_stack: [64]i32 = undefined;
    var poids = computeParamOids(sql, params_obj, &oid_stack, pbufs.jsonb.positions.items);
    defer poids.deinit();
    var result = execWithParams(conn, sql, values, cache_name, poids.oids) orelse retry: {
        if (retriesWithFreshParse(conn, cache_name, sql)) {
            break :retry execWithParams(conn, sql, values, null, poids.oids);
        }
        setPgError(conn, "Query failed", sql);
        return null;
    } orelse {
        setPgError(conn, "Query failed", sql);
        return null;
    };
    defer result.deinit();

    const col_count = result.column_names.len;

    // Interned dict-key array.
    //   * Registry handle → regGetKeys: lock-free & hash-free in steady state,
    //     returning a slice into registry-owned (never-freed) memory.
    //   * No handle → the shared locked interned-key cache (unchanged path).
    // The dict path NO LONGER calls updateColumnCache: that maintained the
    // process-global `last_columns` (Python list building + ref juggling under
    // column_cache_mutex on every call) purely for the tuple path's
    // _db_get_last_columns() compat, which the dict path never uses.
    //
    // Either answers null with the query's error already set. No row has been
    // read at that point, so they are drained before returning: a result left
    // unread keeps this thread's connection mid-query, and every later query on
    // the thread would fail as busy.
    //
    // A result with no columns has no keys to intern, and needs none: a
    // statement that returns nothing answers `[]` and `SELECT FROM t` one
    // empty dict per row, as the tuple path answers `[]` and `[(), ...]`.
    var no_keys: [0]*c.PyObject = .{};
    // The shared cache's array is used by every row below, after its lock is
    // released, so that lookup and every use of it happen inside this thread's
    // key-cache window (see ColumnKeyEpoch). A registry handle's keys are the
    // registry's own and never freed, and no keys need nothing: neither opens
    // one.
    const key_window: ?*ColumnKeyEpoch.Slot = if (col_count == 0 or use_reg) null else ColumnKeyEpoch.slot();
    if (key_window) |w| ColumnKeyEpoch.enter(w);
    defer if (key_window) |w| ColumnKeyEpoch.leave(w);
    const keys_or_null: ?[]*c.PyObject = if (col_count == 0)
        &no_keys
    else if (use_reg)
        regGetKeys(reg_idx, result.column_names, result._oids)
    else blk: {
        const sql_hash = hashSql(sql);
        column_cache_mutex.lockDetaching();
        defer column_cache_mutex.unlock();
        const interned = getOrCreateInternedKeys(sql_hash, result.column_names, result._oids) orelse break :blk null;
        break :blk interned.keys;
    };
    const interned_keys = keys_or_null orelse {
        recoverAfterRowError(result, conn);
        return null;
    };

    // Build list of dicts — same value conversion as db_query but into dicts
    var dict_buf: std.ArrayList(*c.PyObject) = .empty;
    defer dict_buf.deinit(allocator);
    dict_buf.ensureTotalCapacity(allocator, 64) catch {};

    // bounded: ROW_SCRATCH_BYTES of inline row scratch; a row that needs more takes the heap
    // buffer beside it, doubled from the input until it fits.
    var stack_buf: [ROW_SCRATCH_BYTES]u8 = undefined;
    var heap_buf: ?[]u8 = null;
    defer if (heap_buf) |hb| allocator.free(hb);
    var val_buf: []u8 = &stack_buf;

    const presize: c.Py_ssize_t = @intCast(col_count);
    while (true) {
        const row = result.next() catch {
            recoverAfterRowError(result, conn);
            for (dict_buf.items) |d| c.Py_DecRef(d);
            setPgError(conn, "Query failed mid-result", sql);
            return null;
        } orelse break;
        // Pre-size the dict to exactly col_count entries — avoids the
        // resize-during-population step that PyDict_New forces when more
        // than ~5 items are inserted into the default-sized hash table.
        // Measured: ~0.35μs/row dict overhead in bench_db_query_dicts,
        // of which the resize accounts for a meaningful fraction on
        // 10-200 row queries.
        // A row that cannot be held fails the query: skipping it answered the
        // rest as a result one row short.
        const py_dict = py._PyDict_NewPresized(presize) orelse {
            for (dict_buf.items) |d| c.Py_DecRef(d);
            recoverAfterRowError(result, conn);
            return null;
        };
        for (0..col_count) |ci| {
            const py_val = convertColumnValue(&row, ci, &val_buf, &heap_buf) orelse {
                // One column of this row could not be decoded. The rows already
                // built are discarded rather than answered as a short result,
                // and the rest of this result is drained so the connection is
                // left idle instead of desynced.
                c.Py_DecRef(py_dict);
                for (dict_buf.items) |d| c.Py_DecRef(d);
                recoverAfterRowError(result, conn);
                // bounded: ci runs below col_count, which is the length of both the
                // column-name list and the row's OID array.
                return raiseDecodeFailure(result.column_names, ci, row.oids[@intCast(ci)]);
            };
            // PyDict_SetItem does NOT steal refs — IncRef key is handled by interning
            _ = c.PyDict_SetItem(py_dict, interned_keys[ci], py_val);
            // We own the value ref from conversion; SetItem increfs it, so we decref
            c.Py_DecRef(py_val);
        }
        dict_buf.append(allocator, py_dict) catch {
            c.Py_DecRef(py_dict);
            for (dict_buf.items) |d| c.Py_DecRef(d);
            recoverAfterRowError(result, conn);
            _ = c.PyErr_NoMemory();
            return null;
        };
    }

    // Build pre-sized PyList
    const row_count = dict_buf.items.len;
    const py_rows = py.newList(row_count) orelse {
        for (dict_buf.items) |d| c.Py_DecRef(d);
        return null;
    };
    for (dict_buf.items, 0..) |py_dict, ri| {
        c.PyList_SET_ITEM(py_rows, @intCast(ri), py_dict);
    }

    if (c.PyErr_Occurred() != null) {
        c.Py_DecRef(py_rows);
        return null;
    }

    return py_rows;
}

/// The binary header of a pgvector `vector`: a big-endian u16 dimension and two
/// unused bytes, followed by exactly that many big-endian float4 values.
const PGVECTOR_HEADER_BYTES: usize = pg.types.Vector.header_bytes;

/// Raise the ValueError that says why `data`, which `Vector.decode` refused,
/// is not a vector. Shared by the object and JSON renderings so a malformed
/// vector fails both with the same cause.
fn setVectorPayloadError(data: []const u8) void {
    if (data.len < PGVECTOR_HEADER_BYTES) {
        py.setValueError("vector: {d} bytes, shorter than the {d}-byte header", .{ data.len, PGVECTOR_HEADER_BYTES });
        return;
    }
    const dim: usize = std.mem.readInt(u16, data[0..2], .big);
    if (dim == 0) {
        py.setValueError("vector: dimension 0, which pgvector does not permit", .{});
        return;
    }
    // bounded: dim is a u16, so the expected length is at most 4 + 65535 * 4 and
    // cannot overflow.
    py.setValueError("vector: {d} bytes, not the {d} a vector of dimension {d} is", .{ data.len, PGVECTOR_HEADER_BYTES + dim * 4, dim });
}

/// Decode a pgvector `vector` into a list of floats, or null — a decode
/// failure, with a ValueError saying why — for a payload that is not one.
///
/// pgvector has no vector of zero dimensions: its text input refuses `'[]'`
/// and its binary input refuses a zero dimension ("vector must have at least 1
/// dimension"), and the ORM's bind path writes an empty Python list as `'[]'`,
/// which the server therefore refuses on the way in. The decoder agrees with
/// both: a dimension of zero is not a value this type can hold, so it is
/// refused on the way out too — not answered as None, which reads as SQL NULL,
/// and not as `[]`, which is a value no write can store. A payload whose length
/// is not exactly the header plus four bytes per dimension is refused the same
/// way; pgvector's own send function writes exactly that, so anything else is
/// a value the driver was not given whole.
fn pgVectorToPython(data: []const u8) ?*c.PyObject {
    const vec = pg.types.Vector.decode(data) orelse {
        setVectorPayloadError(data);
        return null;
    };
    const floats = vec.toFloats(allocator) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer allocator.free(floats);
    const py_list = py.newList(floats.len) orelse return null;
    for (floats, 0..) |f, fi| {
        // The element's value is a float4's, so it reads as a float4 column does.
        const py_f = c.PyFloat_FromDouble(pg_render.float4AsDouble(f)) orelse {
            // A half-filled list carries NULL slots, which every reader of it
            // would trip over; the row fails instead.
            c.Py_DecRef(py_list);
            return null;
        };
        // checked: the index is below the float count, the number the list above was sized from.
        _ = c.PyList_SetItem(py_list, @intCast(fi), py_f);
    }
    return py_list;
}

/// Update column metadata cache (extracted from db_query for reuse).
/// Caller MUST hold column_cache_mutex. False means the column list could not
/// be built, with the query's error set; the caller fails the query.
fn updateColumnCache(sql_hash: u64, result: *pg.Result) bool {
    const cache = getColumnCache();
    if (cache.get(sql_hash)) |cached_cols| {
        if (last_columns) |old| {
            if (!module_shutting_down.load(.acquire)) c.Py_DecRef(old);
        }
        c.Py_IncRef(cached_cols);
        last_columns = cached_cols;
    } else {
        const py_cols = buildColumnMetadata(result) orelse {
            clearLastColumns();
            return false;
        };
        if (cache.count() >= COLUMN_CACHE_MAX) {
            var evict_it = cache.iterator();
            if (!module_shutting_down.load(.acquire)) {
                while (evict_it.next()) |entry| c.Py_DecRef(entry.value_ptr.*);
            }
            cache.clearAndFree();
        }
        // The cache's reference, handed back when the put fails.
        c.Py_IncRef(py_cols);
        cache.put(sql_hash, py_cols) catch c.Py_DecRef(py_cols);
        if (last_columns) |old| {
            if (!module_shutting_down.load(.acquire)) c.Py_DecRef(old);
        }
        last_columns = py_cols;
    }
    return true;
}

/// Decode one column of one row into the Python object a caller sees.
///
/// Null is the DECODE FAILURE answer and nothing else: the column carried a
/// value this driver could not turn into a Python object — a constructor that
/// raised, an allocation that failed, wire bytes narrower than the type they
/// claim to be. The row loop turns that into the query's own error, keeping
/// whatever the decoder raised as the cause, rather than putting a None in a
/// row that stays well formed and says nothing about what went missing. A SQL
/// NULL, and a type this driver deliberately does not model (the range types; a
/// value the fallback cannot render as text), are VALUES: both answer None.
fn convertColumnValue(row: anytype, ci: usize, val_buf: *[]u8, heap_buf: *?[]u8) ?*c.PyObject {
    // bounded: every caller iterates `for (0..col_count)`, and col_count is the
    // length of both arrays indexed here — the cast is between two spellings of
    // the same unsigned index, not a narrowing.
    if (row.values[@intCast(ci)].is_null) return py.pyNone();

    // bounded: same index, same length as the line above.
    const oid = row.oids[@intCast(ci)];

    // The column's wire bytes, read once for every arm below rather than once
    // per arm — as the server sent them. `Row.get([]const u8)` would take a
    // jsonb value's version byte off (and slice past the end of an empty
    // one); the jsonb arm reads it through `pg_render.jsonbText`, the rule
    // both JSON writers use.
    // bounded: same index, same length as the two lines above — every caller
    // iterates `for (0..col_count)`, which is the length of the row's columns.
    const data = row.values[@intCast(ci)].data;

    return switch (oid) {
        // Integers → Python int, read straight out of the binary value. Every
        // fixed-width read states the width it needs first: the wire is input
        // like any other, and a value narrower than the type it claims is a
        // decode failure rather than a read past the payload.
        21 => if (data.len >= 2) py.newInt(@as(i64, std.mem.readInt(i16, data[0..2], .big))) else null,
        23 => if (data.len >= 4) py.newInt(@as(i64, std.mem.readInt(i32, data[0..4], .big))) else null,
        20 => if (data.len >= 8) py.newInt(std.mem.readInt(i64, data[0..8], .big)) else null,
        // Bool → Python bool
        16 => if (data.len >= 1) (if (data[0] != 0) py.pyTrue() else py.pyFalse()) else null,
        // Float4/8 → Python float
        // A float4 is the double nearest its shortest text (`0.1`, not the
        // widened 0.10000000149011612): what the text protocol's decode and
        // both JSON writers give for the same value.
        700 => blk: {
            if (data.len < 4) break :blk null;
            const n = std.mem.readInt(u32, data[0..4], .big);
            break :blk c.PyFloat_FromDouble(pg_render.float4AsDouble(@bitCast(n)));
        },
        701 => blk: {
            if (data.len < 8) break :blk null;
            const n = std.mem.readInt(i64, data[0..8], .big);
            const v: f64 = @bitCast(n);
            break :blk c.PyFloat_FromDouble(v);
        },
        // Text/varchar/char/name/bpchar → Python str (the binary form IS UTF-8)
        18, 19, 25, 1042, 1043 => py.newString(data),
        // JSON (text format) → Python dict/list/str/int/float/bool/None
        114 => json_parser.jsonToPython(data),
        // JSONB → the same, past the one-byte version marker pg.zig leaves on.
        3802 => blk: {
            const json_text = pg_render.jsonbText(data) orelse break :blk null;
            break :blk json_parser.jsonToPython(json_text);
        },
        // Timestamp (naive) / timestamptz (aware UTC) → Python datetime
        1114, 1184 => if (data.len >= 8)
            pgTimestampToPyDatetime(std.mem.readInt(i64, data[0..8], .big), oid == 1184)
        else
            null,
        // Date → Python date
        1082 => if (data.len >= 4) pgDateToPyDate(std.mem.readInt(i32, data[0..4], .big)) else null,
        // Time → Python time
        1083 => if (data.len >= 8) pgTimeToPyTime(std.mem.readInt(i64, data[0..8], .big)) else null,
        // Numeric → Python Decimal
        1700 => pgNumericToPyDecimal(data),
        // UUID → Python uuid.UUID
        2950 => pgUuidToPyUuid(data),
        // Bytea → Python bytes
        17 => py.newBytes(data),
        // Arrays, every element type the decoder knows, nested dimensions kept.
        1005, 1007, 1016, 1003, 1009, 1015, 1000, 1021, 1022, 1041, 651, 1187, 1115, 1185, 1182, 1183, 1270, 1231, 2951, 1001, 3807, 199 => pgArrayToPyList(data, oid),
        // oid[] carries unsigned four-byte elements.
        1028 => pgArrayToPyList(data, 1028),
        // Interval → Python timedelta
        1186 => if (data.len >= 16) pgIntervalToPyTimedelta(data) else null,
        // INET / CIDR → Python ipaddress object
        869, 650 => pgInetToPython(data),
        // Money → Python Decimal
        790 => pgMoneyToDecimal(data),
        // MACADDR (829) / MACADDR8 (774) → Python str (colon-hex)
        829, 774 => pgMacaddrToPython(data),
        // RANGE types — a type this driver does not model. None is the value,
        // deliberately, not a failure: the decoder never set out to build one.
        3904, 3926, 3906, 3908, 3910, 3912 => py.pyNone(),
        // TIMETZ → Python time with a tzinfo
        1266 => if (data.len >= 12)
            pgTimetzToPython(std.mem.readInt(i64, data[0..8], .big), std.mem.readInt(i32, data[8..12], .big))
        else
            null,
        // XML, pg_node_tree, unknown, refcursor, cstring → Python str. Each
        // is sent as its text in the session's encoding (`pq_sendtext`), as
        // `text` is; the fallback below would have JSON-escaped it, and under
        // a session that is not UTF8 answered bytes that are not UTF-8 as a
        // hex string or None.
        142, 194, 705, 1790, 2275 => py.newString(data),
        // JSONPATH → Python str: a version byte, then the path's text.
        4072 => if (data.len >= 1 and data[0] == JSONPATH_VERSION) py.newString(data[1..]) else null,
        // BIT / VARBIT → Python int
        1560, 1562 => pgBitToPython(data),
        // TSVECTOR → list[tuple[str, list[int]]]
        3614 => pgTsvectorToPython(data),
        // TSQUERY → Python str
        3615 => pgTsqueryToPython(data, row.clientEncoding()),
        // PG_LSN → Python str
        3220 => blk: {
            // An LSN is exactly eight bytes on the wire; any other width is a
            // value the driver was not given whole, not text to hand back.
            if (data.len != 8) break :blk null;
            const lsn = std.mem.readInt(u64, data[0..8], .big);
            // bounded: LSN_TEXT_MAX is the width of the two hexadecimal halves and
            // their separator, and pgLsnToStr refuses rather than writing a partial one.
            var buf: [pg_render.LSN_TEXT_MAX]u8 = undefined;
            const txt = pg_render.pgLsnToStr(lsn, &buf) orelse break :blk null;
            break :blk py.newString(txt);
        },
        // TID → Python str `(block,offset)`, its ::text form.
        pg_render.OID_TID => blk: {
            // bounded: TID_TEXT_MAX covers a u32 block, a u16 offset, the parentheses and the
            // comma; tidToStr refuses rather than writing a partial value.
            var tbuf: [pg_render.TID_TEXT_MAX]u8 = undefined;
            const txt = pg_render.tidToStr(data, &tbuf) orelse break :blk null;
            break :blk py.newString(txt);
        },
        else => blk: {
            // OID, XID, CID, XID8 and the reg* types → Python int, the number
            // their binary form is (a reg* type's text would be a catalogue
            // name; the driver renders the OID on every path). A payload that
            // is not exactly the type's width is a decode failure.
            if (pg_render.unsignedWidth(oid) != null) {
                const v = pg_render.unsignedValue(oid, data) orelse break :blk null;
                break :blk c.PyLong_FromUnsignedLongLong(v);
            }
            // Extension types: the OIDs this row's own database assigned them.
            if (row.ext.hstore != 0 and oid == row.ext.hstore) break :blk pgHstoreToPyDict(data);
            if (row.ext.vector != 0 and oid == row.ext.vector)
                break :blk pgVectorToPython(data);
            // The types this row's database numbered for itself, as the
            // catalogue named them when the statement ran: an enum label or a
            // string-category value (citext) is text; an array of those is a
            // list of str, read by the array decoder's text arm.
            const ct = row.columnType(ci);
            switch (ct.class) {
                .text => break :blk py.newString(data),
                .array => if (ct.elem == .text) break :blk pgArrayToPyList(data, oid),
                .builtin, .other => {},
            }
            // Anything else with no arm here: render the value through the
            // driver's JSON writer and hand back what that JSON says — an
            // array's list, a string's text. NoSpace is the writer's grow
            // signal and is retried once in a buffer sized for the value;
            // Malformed is a decode failure.
            // checked: ci is a column index below the row's own column count, and
            // writeJsonValue answers NoSpace rather than writing past the buffer it is given -
            // which is what the retry with a larger buffer below is for.
            const written = row.writeJsonValue(@intCast(ci), val_buf.*) catch |err| switch (err) {
                error.Malformed => break :blk null,
                error.NoSpace => {
                    const new_size = if (heap_buf.*) |hb| hb.len * 2 else ROW_SCRATCH_BYTES * 16;
                    const new_buf = allocator.alloc(u8, new_size) catch {
                        _ = c.PyErr_NoMemory();
                        break :blk null;
                    };
                    if (heap_buf.*) |hb| allocator.free(hb);
                    heap_buf.* = new_buf;
                    val_buf.* = new_buf;
                    // checked: ci is a column index below the row's own column count, and
                    // writeJsonValue answers NoSpace rather than writing past the buffer it is
                    // given - which is what the larger buffer above was allocated for.
                    const retry = row.writeJsonValue(@intCast(ci), val_buf.*) catch break :blk null;
                    break :blk json_parser.jsonToPython(val_buf.*[0..retry]);
                },
            };
            break :blk json_parser.jsonToPython(val_buf.*[0..written]);
        },
    };
}

// ── _db_query_json(pool_handle, sql, params) → bytes ────────────────────────
// Returns query results as a JSON array bytes object, built entirely in Zig.
// No Python dict/list creation, no json.dumps. PostgreSQL binary → JSON bytes.

/// Pre-built JSON key fragments for each column position.
/// Column 0: '{"key":' , Column N: ',"key":' — the key JSON-escaped, so a
/// column alias holding a quote or a backslash is still a JSON key.
const JsonKeyFragments = struct {
    fragments: [][]const u8,
    /// The column names the fragments were built from, as the server sent
    /// them: what a later result's names are compared against.
    names: [][]const u8,
    count: usize,
};
var json_key_cache: ?std.AutoHashMap(u64, JsonKeyFragments) = null;

fn getJsonKeyCache() *std.AutoHashMap(u64, JsonKeyFragments) {
    if (json_key_cache) |*jkc| return jkc;
    json_key_cache = std.AutoHashMap(u64, JsonKeyFragments).init(allocator);
    return &json_key_cache.?;
}

/// Free every allocation of one cache entry.
fn freeJsonKeyFragments(entry: JsonKeyFragments) void {
    for (entry.fragments) |f| allocator.free(f);
    allocator.free(entry.fragments);
    for (entry.names) |n| allocator.free(n);
    allocator.free(entry.names);
}

/// True when `entry` was built for exactly these column names.
fn jsonKeysMatch(entry: JsonKeyFragments, col_names: []const []const u8) bool {
    if (entry.count != col_names.len) return false;
    for (entry.names, col_names) |cached, name| {
        if (!std.mem.eql(u8, cached, name)) return false;
    }
    return true;
}

/// Build one entry's fragments and names; null (nothing kept) on allocation
/// failure.
fn buildJsonKeyFragments(col_names: []const []const u8) ?JsonKeyFragments {
    const col_count = col_names.len;
    const fragments = allocator.alloc([]const u8, col_count) catch return null;
    const names = allocator.alloc([]const u8, col_count) catch {
        allocator.free(fragments);
        return null;
    };
    var built: usize = 0;
    build: {
        for (col_names, 0..) |name, i| {
            var frag: std.ArrayList(u8) = .empty;
            // Column 0: '{"name":' , others: ',"name":'
            frag.append(allocator, if (i == 0) '{' else ',') catch {
                frag.deinit(allocator);
                break :build;
            };
            writeJsonString(allocator, &frag, name) catch {
                frag.deinit(allocator);
                break :build;
            };
            frag.append(allocator, ':') catch {
                frag.deinit(allocator);
                break :build;
            };
            const owned_name = allocator.dupe(u8, name) catch {
                frag.deinit(allocator);
                break :build;
            };
            fragments[i] = frag.toOwnedSlice(allocator) catch {
                allocator.free(owned_name);
                frag.deinit(allocator);
                break :build;
            };
            names[i] = owned_name;
            built = i + 1;
        }
        return .{ .fragments = fragments, .names = names, .count = col_count };
    }
    for (fragments[0..built]) |f| allocator.free(f);
    for (names[0..built]) |n| allocator.free(n);
    allocator.free(fragments);
    allocator.free(names);
    return null;
}

/// Get or build the key fragments for a result's columns. Caller MUST hold
/// column_cache_mutex.
///
/// A cached entry is used only when it was built for exactly the result's
/// column names. The cache is keyed by the SQL text, and the same text can
/// describe different names: a table dropped and recreated, or a session
/// whose client_encoding changed, which re-encodes every non-ASCII alias.
/// Without the check the first spelling a statement was run under was the one
/// every later run's document carried — bytes in an encoding the document is
/// not in, or a column that no longer exists.
///
/// A stale entry, and every entry when the cache is full, is retired rather
/// than freed: `_db_query_json` renders from the fragments after releasing the
/// lock, inside a `ColumnKeyEpoch` window, so another thread may still be
/// reading them. They are freed once every such window has closed.
fn getOrCreateJsonKeys(sql_hash: u64, col_names: [][]const u8) ?JsonKeyFragments {
    const jkc = getJsonKeyCache();
    if (jkc.get(sql_hash)) |existing| {
        if (jsonKeysMatch(existing, col_names)) return existing;
        _ = jkc.remove(sql_hash);
        retireJsonKeys(existing);
    }

    const col_count = col_names.len;
    if (col_count == 0) return null;

    const entry = buildJsonKeyFragments(col_names) orelse return null;
    if (jkc.count() >= COLUMN_CACHE_MAX) retireAllEntries(JsonKeyFragments, jkc);
    jkc.put(sql_hash, entry) catch {
        freeJsonKeyFragments(entry);
        return null;
    };
    return entry;
}

pub fn db_query_json(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    var params_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lsO", &pool_handle, &sql_c, &params_obj) == 0) return null;

    const sql = std.mem.span(sql_c);

    // Extract params
    var stack_strs: [64]?[]const u8 = undefined;
    // bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to
    // the overflow buffer and then to the heap, both sized from the input - nothing is written
    // past this.
    var stack_bufs: [64][64]u8 = undefined;
    var pbufs = initParamBufs(params_obj, &stack_strs, &stack_bufs) orelse return null;
    defer pbufs.deinit();
    // bounded: 1 KB of inline overflow for parameter text; a value that needs more takes the
    // heap allocation beside it, sized from the value.
    var overflow_stack: [1024]u8 = undefined;
    var overflow_buf: []u8 = &overflow_stack;
    var overflow_pos: usize = 0;
    var overflow_heap: ?[]u8 = null;
    defer if (overflow_heap) |hb| allocator.free(hb);
    var param_count: usize = pbufs.count;
    extractParams(params_obj, pbufs.strs, pbufs.num_bufs, &param_count, &overflow_buf, &overflow_pos, &overflow_heap, &pbufs.sequences, &pbufs.jsonb) orelse return null;

    // Acquire connection
    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("Database connection unavailable");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Execute query
    const values = pbufs.strs[0..param_count];
    var prep_buf: PrepNameBuf = undefined;
    const prep_name = getPreparedName(sql, &prep_buf);
    const cache_name: ?[]const u8 = if (prep_name.len > 0) prep_name else null;
    // Inferred Parse-time param type OIDs (fixes `col = ANY(ARRAY[$1,...])`).
    // bounded: 64 inferred parameter OIDs inline; a longer list takes the heap allocation
    // beside it, sized from the list.
    var oid_stack: [64]i32 = undefined;
    var poids = computeParamOids(sql, params_obj, &oid_stack, pbufs.jsonb.positions.items);
    defer poids.deinit();
    var result = execWithParams(conn, sql, values, cache_name, poids.oids) orelse retry: {
        if (retriesWithFreshParse(conn, cache_name, sql)) {
            break :retry execWithParams(conn, sql, values, null, poids.oids);
        }
        setPgError(conn, "Query failed", sql);
        return null;
    } orelse {
        setPgError(conn, "Query failed", sql);
        return null;
    };
    defer result.deinit();

    const col_count = result.column_names.len;
    const sql_hash = hashSql(sql);

    // Get pre-built JSON key fragments. A result with no columns has none to
    // build: it renders as `[]` for a statement that returns nothing and as
    // one `{}` per row for `SELECT FROM t`.
    //
    // The fragments are read until the document is complete, long after the
    // lock below is released, so the lookup and every use of them happen
    // inside this thread's key-cache window: an entry another thread evicts
    // meanwhile is retired, and freed only once this window has closed.
    const key_window = ColumnKeyEpoch.slot();
    ColumnKeyEpoch.enter(key_window);
    defer ColumnKeyEpoch.leave(key_window);
    var fragments: []const []const u8 = &.{};
    const metadata_built = blk: {
        column_cache_mutex.lockDetaching();
        defer column_cache_mutex.unlock();
        if (col_count > 0) {
            const json_keys = getOrCreateJsonKeys(sql_hash, result.column_names) orelse {
                py.setError("Failed to create JSON keys", .{});
                break :blk false;
            };
            fragments = json_keys.fragments;
        }
        break :blk updateColumnCache(sql_hash, result);
    };
    if (!metadata_built) {
        // No row has been read yet: drain them so the connection is left idle
        // for the next query on this thread rather than stuck mid-result.
        recoverAfterRowError(result, conn);
        return null;
    }

    // Build JSON output into a growable buffer. A column that cannot be
    // rendered, an append the allocator refuses, and a result that breaks
    // mid-stream each fail the query: answering the bytes built so far would
    // hand the caller a document that is short, or not JSON, as success.
    var json_buf: std.ArrayList(u8) = .empty;
    defer json_buf.deinit(allocator);
    var failure: JsonRowFailure = .{};
    // A session whose client_encoding is not UTF8 sends its text in that
    // encoding, and the renderers copy text bytes into the document as they
    // are; only then is each rendered value checked. A UTF8 session's text is
    // UTF-8 by the server's own conversion, so its path is unchanged.
    const check_utf8 = !conn.clientEncodingIsUtf8();
    renderJsonRows(result, &json_buf, fragments, col_count, check_utf8, &failure) catch |err| {
        recoverAfterRowError(result, conn);
        switch (err) {
            error.RowStream => setPgError(conn, "Query failed mid-result", sql),
            error.OutOfMemory => _ = c.PyErr_NoMemory(),
            error.Malformed => _ = raiseDecodeFailure(result.column_names, failure.ci, failure.oid),
        }
        return null;
    };

    // Return as Python bytes
    return c.PyBytes_FromStringAndSize(json_buf.items.ptr, @intCast(json_buf.items.len));
}

/// The column a `renderJsonRows` decode failure happened in.
const JsonRowFailure = struct { ci: usize = 0, oid: i32 = 0 };

/// Render every row of `result` as the JSON array `_db_query_json` answers.
/// `error.RowStream` is the result's own failure mid-stream; `error.Malformed`
/// names its column in `failure`, with the reason set as the pending exception
/// where there is one to give.
fn renderJsonRows(
    result: *pg.Result,
    buf: *std.ArrayList(u8),
    fragments: []const []const u8,
    col_count: usize,
    check_utf8: bool,
    failure: *JsonRowFailure,
) (JsonRenderError || error{RowStream})!void {
    try buf.ensureTotalCapacity(allocator, 4096);
    buf.appendAssumeCapacity('[');
    var row_idx: usize = 0;
    while (true) {
        const row = (result.next() catch return error.RowStream) orelse break;
        if (row_idx > 0) try buf.append(allocator, ',');
        for (0..col_count) |ci| {
            try buf.appendSlice(allocator, fragments[ci]);
            if (row.values[ci].is_null) {
                try buf.appendSlice(allocator, "null");
                continue;
            }
            const oid = row.oids[ci];
            const value_start = buf.items.len;
            writeJsonColumnValue(allocator, buf, &row, ci, oid) catch |err| {
                if (err == error.Malformed) {
                    failure.* = .{ .ci = ci, .oid = oid };
                    // The same cause the object path's decoder raises.
                    if (row.ext.vector != 0 and oid == row.ext.vector)
                        setVectorPayloadError(row.values[ci].data);
                    // INET (869) / CIDR (650).
                    if (oid == 869 or oid == 650)
                        setInetPayloadError(row.values[ci].data);
                }
                return err;
            };
            // Text in another encoding would go into the document as bytes that
            // are not UTF-8, and a document that is not UTF-8 is not JSON. The
            // object path fails the same value building its str; so does this.
            if (check_utf8 and !std.unicode.utf8ValidateSlice(buf.items[value_start..])) {
                failure.* = .{ .ci = ci, .oid = oid };
                py.setValueError("the value is not UTF-8: the session's client_encoding is not UTF8, and a JSON document must be", .{});
                return error.Malformed;
            }
        }
        // The object's opening brace rides on the first column's key fragment;
        // a row with no columns has no fragment to carry it.
        if (col_count == 0) try buf.append(allocator, '{');
        try buf.append(allocator, '}');
        row_idx += 1;
    }
    try buf.append(allocator, ']');
}

/// How rendering one column of `_db_query_json` can fail. `OutOfMemory` is the
/// output buffer's; `Malformed` is the value's — its wire bytes are not a value
/// of the type they claim to be, which the object path fails the query for.
/// Neither is ever answered as a `null` or a `[]` spliced into the document: a
/// reader cannot tell either from a value the server sent, and an append that
/// failed quietly leaves a document that is short or not JSON at all.
const JsonRenderError = error{ OutOfMemory, Malformed };

/// Write a column value as JSON into the output buffer.
fn writeJsonColumnValue(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), row: anytype, ci: usize, oid: i32) JsonRenderError!void {
    // The wire bytes as the server sent them (the caller has already rendered
    // a NULL): a jsonb value keeps its version byte, which
    // `pg_render.jsonDocument` reads — the rule the auto-CRUD writer, handed
    // the same raw bytes, uses. `Row.get([]const u8)` would take it off.
    // checked: ci is a column index below the row's own column count.
    const data = row.values[@intCast(ci)].data;
    // Arrays carry a multi-dimensional structure, handled before the scalar
    // switch so the output is a (possibly nested) JSON array — the else-branch
    // used to splice raw binary array bytes as a string (broken JSON).
    switch (oid) {
        1005, 1007, 1016, 1028, 1000, 1021, 1022, 1003, 1009, 1015, 1115, 1185, 1182, 1183, 1270, 1231, 2951, 1001, 3807, 199, 1041, 651, 1187 => return writeJsonArray(alloc, buf, data, oid),
        else => {},
    }
    // A type the row's database numbered for itself, as the catalogue named it
    // when the statement ran — read here per column from the result's own
    // resolution, never from anything shared. An array of any element type (an
    // enum array, a `"char"[]`) is rendered element by element under the
    // element OID its header names.
    const ct = row.columnType(ci);
    if (ct.class == .array) return writeJsonAnyArray(alloc, buf, data, .{ .class = ct.elem, .ext = row.ext, .encoding = row.clientEncoding() });
    // The session's encoding is read only for the one type whose text needs
    // it, not for every column of every row.
    const encoding: pg.types.ClientEncoding = if (oid == 3615) row.clientEncoding() else .utf8;
    return writeJsonDatum(alloc, buf, data, oid, .{ .class = ct.class, .ext = row.ext, .encoding = encoding });
}

/// What `writeJsonDatum` needs beyond a value's bytes and OID: the class the
/// row's database's catalogue gave the type, that database's extension OIDs,
/// and the session's encoding (a tsquery's text depends on it).
const DatumContext = struct {
    class: pg.types.catalog.TypeClass = .builtin,
    ext: pg.types.ExtensionOids = .{},
    encoding: pg.types.ClientEncoding = .utf8,
};

/// One non-array value of type `oid` as JSON: a column's, or an element of an
/// array whose element type the catalogue named.
fn writeJsonDatum(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, oid: i32, ctx: DatumContext) JsonRenderError!void {
    // An enum label, or a string-category value such as citext: text in the
    // session's encoding, which goes out as `text` does — under a session that
    // is not UTF8 the caller's check then refuses one that is not UTF-8, where
    // the fallback would have written its bytes as a hex string a reader takes
    // for the value.
    if (ctx.class == .text and !pg.types.catalog.hasArm(oid)) return writeJsonString(alloc, buf, data);
    // Extension types — their OIDs are the ones this row's database assigned,
    // so they cannot be cases in a switch. Each renders as the object path's
    // value does: a vector as its list of floats, an hstore as its mapping.
    if (ctx.ext.vector != 0 and oid == ctx.ext.vector) {
        const vec = pg.types.Vector.decode(data) orelse return error.Malformed;
        return writeJsonVector(alloc, buf, vec);
    }
    if (ctx.ext.hstore != 0 and oid == ctx.ext.hstore) return writeJsonHstore(alloc, buf, data);
    // A tsquery's text depends on the session's encoding, which the scalar
    // writer (shared with the built-in arrays' elements) does not have.
    if (oid == 3615) return writeJsonTsquery(alloc, buf, data, ctx.encoding);
    return writeJsonScalar(alloc, buf, data, oid);
}

/// A binary array of any element type, each element written by
/// `writeJsonDatum` under the element OID the array's own header names, with
/// `elem.class` the catalogue's class for it. PostgreSQL has no array whose
/// elements are arrays, so an element OID naming an array type is a payload
/// this is not, and `error.Malformed`.
fn writeJsonAnyArray(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, elem: DatumContext) JsonRenderError!void {
    const hdr = readArrayHeader(data) orelse return error.Malformed;
    const elem_oid = std.mem.readInt(i32, data[8..12], .big);
    if (isJsonArrayOid(elem_oid)) return error.Malformed;
    if (hdr.ndim == 0) return buf.appendSlice(alloc, "[]");
    var offset = hdr.data_off;
    const spec = ArrayElemSpec{ .oid = elem_oid, .datum = elem };
    // checked: readArrayHeader refuses a negative ndim and one past MAX_ARRAY_DIMS, which is
    // the size of the dims array.
    return writeJsonArrayDim(alloc, buf, data, &offset, hdr.dims[0..@intCast(hdr.ndim)], 0, spec);
}

/// Whether `oid` is an array type `writeJsonColumnValue` decodes by number.
fn isJsonArrayOid(oid: i32) bool {
    return switch (oid) {
        1005, 1007, 1016, 1028, 1000, 1021, 1022, 1003, 1009, 1015, 1115, 1185, 1182, 1183, 1270, 1231, 2951, 1001, 3807, 199, 1041, 651, 1187 => true,
        else => false,
    };
}

/// How an array's elements are written: under `oid`, and — for an array whose
/// element type the catalogue named — through `writeJsonDatum` with `datum`;
/// a built-in array's elements (`datum` null) go straight to the scalar writer.
const ArrayElemSpec = struct {
    oid: i32,
    datum: ?DatumContext = null,
};

/// An hstore as the JSON object the object path's dict is: each key a string,
/// each value a string or null. The payload is read by the reader the object
/// path uses, so a pair it refuses fails here too.
fn writeJsonHstore(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8) JsonRenderError!void {
    var it = pg.types.tsearch.HstoreIter.init(data);
    try buf.append(alloc, '{');
    var first = true;
    while (try it.next()) |pair| {
        if (!first) try buf.append(alloc, ',');
        first = false;
        try writeJsonUtf8String(alloc, buf, pair.key);
        try buf.append(alloc, ':');
        if (pair.value) |v| try writeJsonUtf8String(alloc, buf, v) else try buf.appendSlice(alloc, "null");
    }
    try buf.append(alloc, '}');
}

/// A tsvector as the JSON form of the object path's list of
/// `(lexeme, [positions])` tuples: `[["lexeme",[1,2]],...]`.
fn writeJsonTsvector(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8) JsonRenderError!void {
    var it = pg.types.tsearch.TsvectorIter.init(data);
    try buf.append(alloc, '[');
    var first = true;
    while (try it.next()) |lx| {
        if (!first) try buf.append(alloc, ',');
        first = false;
        try buf.append(alloc, '[');
        try writeJsonUtf8String(alloc, buf, lx.lexeme);
        try buf.appendSlice(alloc, ",[");
        for (0..lx.positionCount()) |pi| {
            if (pi > 0) try buf.append(alloc, ',');
            try appendDecimal(alloc, buf, lx.position(pi));
        }
        try buf.appendSlice(alloc, "]]");
    }
    try buf.append(alloc, ']');
}

/// A tsquery as the JSON string of the object path's text, rendered in the
/// session's client encoding, `encoding`.
fn writeJsonTsquery(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, encoding: pg.types.ClientEncoding) JsonRenderError!void {
    var text: std.ArrayList(u8) = .empty;
    defer text.deinit(alloc);
    try pg.types.tsearch.renderTsquery(alloc, data, encoding, pg.types.tsearch.ListSink{ .alloc = alloc, .list = &text });
    try writeJsonUtf8String(alloc, buf, text.items);
}

/// A JSON string of text the object path would build a `str` from — which it
/// refuses for bytes that are not UTF-8, so this does too.
fn writeJsonUtf8String(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8) JsonRenderError!void {
    if (!std.unicode.utf8ValidateSlice(data)) return error.Malformed;
    return writeJsonString(alloc, buf, data);
}

/// Append `v` in decimal.
fn appendDecimal(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), v: anytype) JsonRenderError!void {
    try buf.print(alloc, "{d}", .{v});
}

/// Render one PostgreSQL scalar binary value (already fetched into `data`) as
/// JSON. Shared by the top-level column writer and the array element writer.
///
/// Each arm renders what the object path's value renders as, and fails where
/// the object path fails: a payload narrower than its type's fixed width, or
/// one its renderer refuses, is `error.Malformed`. `null` is written only for
/// what the object path answers as None — a date outside the years Python can
/// hold, a range type this driver does not model. A non-finite float is the
/// bare token (`pg_render.floatJsonText`), which reads back as the float.
fn writeJsonScalar(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, oid: i32) JsonRenderError!void {
    switch (oid) {
        // Integers → digits
        21 => {
            if (data.len < 2) return error.Malformed;
            try appendDecimal(alloc, buf, std.mem.readInt(i16, data[0..2], .big));
        },
        23 => {
            if (data.len < 4) return error.Malformed;
            try appendDecimal(alloc, buf, std.mem.readInt(i32, data[0..4], .big));
        },
        20 => {
            if (data.len < 8) return error.Malformed;
            try appendDecimal(alloc, buf, std.mem.readInt(i64, data[0..8], .big));
        },
        // Bool → true/false
        16 => {
            if (data.len < 1) return error.Malformed;
            try buf.appendSlice(alloc, if (data[0] != 0) "true" else "false");
        },
        // Text-bearing types → quoted string with JSON escaping. Each of them
        // is sent as its text in the session's encoding: text, varchar, name,
        // bpchar, and xml, pg_node_tree, unknown, refcursor and cstring, which
        // used to reach the fallback below and go out as a hex string when
        // their bytes were not UTF-8. Under a session that is not UTF8 the
        // caller checks every rendered value, so one that is not UTF-8 fails
        // the query instead.
        19, 25, 142, 194, 705, 1042, 1043, 1790, 2275 => try writeJsonString(alloc, buf, data),
        // "CHAR" → its one byte as a string. `charsend` writes that byte as it
        // is, in no encoding at all, so a byte of 0x80 or above is not UTF-8
        // under any session; the object path's str refuses it, and so does
        // this, rather than putting it into the document raw.
        18 => try writeJsonUtf8String(alloc, buf, data),
        // JSONPATH → a version byte, then the path's text.
        4072 => {
            if (data.len == 0 or data[0] != JSONPATH_VERSION) return error.Malformed;
            try writeJsonString(alloc, buf, data[1..]);
        },
        // JSON (114) / JSONB (3802) → the compact document
        // `pg_render.jsonDocument` writes, the one the auto-CRUD writer emits.
        114, 3802 => try appendJsonDocument(alloc, buf, data, oid),
        // BYTEA → `\xDEADBEEF` hex string (matches PG ::text; never raw binary).
        17 => try writeJsonHexString(alloc, buf, data),
        // BIT / VARBIT → the `'0'`/`'1'` digits, PostgreSQL's ::text form and
        // the exact bits the dict path's integer is built from. A digit string
        // rather than a number because a bit string carries its WIDTH, which an
        // integer drops: `b'00001010'` and `b'1010'` are different values that
        // would both render as 10.
        1560, 1562 => {
            const nbits = pg_render.bitCount(data) orelse return error.Malformed;
            if (nbits == 0) return writeJsonString(alloc, buf, "");
            const digits = try alloc.alloc(u8, nbits);
            defer alloc.free(digits);
            pg_render.writeBitDigits(data, nbits, digits);
            try writeJsonString(alloc, buf, digits);
        },
        // RANGE types — no native decode; emit null (matches object-path None).
        3904, 3926, 3906, 3908, 3910, 3912 => try buf.appendSlice(alloc, "null"),
        // TSVECTOR — the object path's list of tuples, read by the same
        // reader. (TSQUERY is dispatched by writeJsonColumnValue, which has the
        // session's encoding its text is rendered in.)
        3614 => try writeJsonTsvector(alloc, buf, data),
        else => {
            // Float4 and float8, numeric, uuid, the date/time family, money,
            // macaddr, inet, cidr, pg_lsn, timetz and interval: the one
            // renderer per type in
            // `pg_render.jsonText`, which the auto-CRUD writer in pg/result.zig
            // dispatches through as well, so the two JSON paths cannot write
            // one of these values two ways. Each writes the text the object
            // path's value renders as: an ISO date or duration, an address
            // `ipaddress` parses back, `str(Decimal)`.
            // bounded: JSON_TEXT_MAX is the widest text any jsonText arm writes (a 64-group
            // NUMERIC), and every arm refuses rather than writing past it.
            var tbuf: [pg_render.JSON_TEXT_MAX]u8 = undefined;
            if (pg_render.jsonText(oid, data, &tbuf)) |rendered| return switch (rendered) {
                .number => |digits| buf.appendSlice(alloc, digits),
                .string => |text| writeJsonString(alloc, buf, text),
                .null_value => buf.appendSlice(alloc, "null"),
                .malformed => error.Malformed,
            };
            // (pgvector, hstore and the types the row's database's catalogue
            // named are dispatched by writeJsonDatum.)
            // What reaches here is a type the driver has no arm for: a binary
            // built-in (point, box, ...) or an extension type it was
            // not told about. Every text-bearing type it knows has an arm
            // above. Bytes that happen to be UTF-8 are quoted; anything else is
            // hex-encoded rather than emitted as raw bytes, which would produce
            // invalid JSON.
            if (std.unicode.utf8ValidateSlice(data)) {
                try writeJsonString(alloc, buf, data);
            } else {
                try writeJsonHexString(alloc, buf, data);
            }
        },
    }
}

/// A decoded pgvector value as a JSON array of the floats the object path's
/// list holds, each rendered the way a float4 column is.
fn writeJsonVector(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), vec: pg.types.Vector) JsonRenderError!void {
    const floats = try vec.toFloats(alloc);
    defer alloc.free(floats);
    try buf.append(alloc, '[');
    for (floats, 0..) |f, i| {
        if (i > 0) try buf.append(alloc, ',');
        // bounded: FLOAT_TEXT_MAX covers every floatJsonText output.
        var tbuf: [pg_render.FLOAT_TEXT_MAX]u8 = undefined;
        try buf.appendSlice(alloc, pg_render.floatJsonText(f32, f, &tbuf) orelse return error.Malformed);
    }
    try buf.append(alloc, ']');
}

/// Map an array type OID to its element (scalar) type OID for JSON rendering.
fn arrayElemOid(array_oid: i32) i32 {
    return switch (array_oid) {
        1005 => 21,
        1007 => 23,
        1016 => 20,
        1028 => 26, // oid[] elements are unsigned: rendered as oid, never as a signed int4
        1000 => 16,
        1021 => 700,
        1022 => 701,
        1003, 1009, 1015 => 25,
        1115 => 1114,
        1185 => 1184,
        1182 => 1082,
        1183 => 1083,
        1270 => 1266,
        1231 => 1700,
        2951 => 2950,
        1001 => 17,
        3807 => 3802,
        199 => 114,
        // inet[] / cidr[] / interval[] decode element-wise like their scalars.
        // They used to fall to the `else` below and be read as text, which for
        // a binary wire form meant the element bytes spliced into the JSON.
        1041 => 869,
        651 => 650,
        1187 => 1186,
        else => 25,
    };
}

/// Recursively write dimension `dim_idx` of a binary array as a JSON array,
/// advancing `offset` through the row-major element stream. A payload that
/// ends before the elements its dimensions promise is malformed, as it is on
/// the object path; a negative element length is the array's NULL.
fn writeJsonArrayDim(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, offset: *usize, dims: []const i32, dim_idx: usize, elem: ArrayElemSpec) JsonRenderError!void {
    try buf.append(alloc, '[');
    const count = dims[dim_idx];
    const is_leaf = dim_idx + 1 >= dims.len;
    var i: i32 = 0;
    while (i < count) : (i += 1) {
        if (i > 0) try buf.append(alloc, ',');
        if (is_leaf) {
            if (offset.* + 4 > data.len) return error.Malformed;
            const elem_len = std.mem.readInt(i32, data[offset.*..][0..4], .big);
            offset.* += 4;
            if (elem_len < 0) {
                try buf.appendSlice(alloc, "null");
                continue;
            }
            // checked: the branch above handles a negative element length as a NULL.
            const elen: usize = @intCast(elem_len);
            if (offset.* + elen > data.len) return error.Malformed;
            const value = data[offset.*..][0..elen];
            if (elem.datum) |ctx| {
                try writeJsonDatum(alloc, buf, value, elem.oid, ctx);
            } else {
                try writeJsonScalar(alloc, buf, value, elem.oid);
            }
            offset.* += elen;
        } else {
            try writeJsonArrayDim(alloc, buf, data, offset, dims, dim_idx + 1, elem);
        }
    }
    try buf.append(alloc, ']');
}

/// Write a PostgreSQL binary array as a (possibly nested) JSON array. A header
/// that cannot be read is malformed — `[]` would say the column held an empty
/// array; an empty array is its own header with ndim 0.
fn writeJsonArray(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, array_oid: i32) JsonRenderError!void {
    const hdr = readArrayHeader(data) orelse return error.Malformed;
    if (hdr.ndim == 0) return buf.appendSlice(alloc, "[]");
    var offset = hdr.data_off;
    // checked: readArrayHeader refuses a negative ndim and one past MAX_ARRAY_DIMS, which is
    // the size of the dims array.
    return writeJsonArrayDim(alloc, buf, data, &offset, hdr.dims[0..@intCast(hdr.ndim)], 0, .{ .oid = arrayElemOid(array_oid) });
}

/// Write raw bytes as a JSON string in PostgreSQL bytea `\xDEADBEEF` hex form.
/// The leading backslash is JSON-escaped (`\\x`), so the decoded string is
/// exactly what a `bytea::text` read returns.
fn writeJsonHexString(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8) JsonRenderError!void {
    const hex = "0123456789abcdef";
    try buf.ensureUnusedCapacity(alloc, data.len * 2 + 5);
    buf.appendAssumeCapacity('"');
    buf.appendSliceAssumeCapacity("\\\\x"); // JSON `\\x` → decoded `\x`
    for (data) |b| {
        buf.appendAssumeCapacity(hex[b >> 4]);
        buf.appendAssumeCapacity(hex[b & 0x0f]);
    }
    buf.appendAssumeCapacity('"');
}

/// Append a json or jsonb value as `pg_render.jsonDocument` renders it — the
/// compact document the auto-CRUD writer emits too. Compaction only shrinks,
/// so `data.len` bytes reserved are enough and it writes in place.
fn appendJsonDocument(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8, oid: i32) JsonRenderError!void {
    try buf.ensureUnusedCapacity(alloc, data.len);
    const start = buf.items.len;
    const n = pg_render.jsonDocument(oid, data, buf.items.ptr[start .. start + data.len]) catch |err| return switch (err) {
        error.Malformed => error.Malformed,
        // checked: data.len bytes are reserved and the document is never longer than data.
        error.NoSpace => unreachable,
    };
    buf.items.len = start + n;
}

/// Write a JSON-escaped string value: "text" with \n, \t, \\, \", etc.
fn writeJsonString(alloc: std.mem.Allocator, buf: *std.ArrayList(u8), data: []const u8) JsonRenderError!void {
    try buf.append(alloc, '"');
    for (data) |byte| {
        switch (byte) {
            '"' => try buf.appendSlice(alloc, "\\\""),
            '\\' => try buf.appendSlice(alloc, "\\\\"),
            '\n' => try buf.appendSlice(alloc, "\\n"),
            '\r' => try buf.appendSlice(alloc, "\\r"),
            '\t' => try buf.appendSlice(alloc, "\\t"),
            0x08 => try buf.appendSlice(alloc, "\\b"),
            0x0c => try buf.appendSlice(alloc, "\\f"),
            else => {
                if (byte < 0x20) {
                    // Control character → \u00xx, lower-case hex: the
                    // spelling the auto-CRUD row writer and the platform
                    // encoder use, so one row reads as the same bytes
                    // through every native JSON path.
                    try buf.print(alloc, "\\u{x:0>4}", .{byte});
                } else {
                    try buf.append(alloc, byte);
                }
            },
        }
    }
    try buf.append(alloc, '"');
}

// ── _db_execute(sql, params_list) → affected-row count (int) ────────────────
// For INSERT/UPDATE/DELETE — returns the affected row count as a Python int
// (parsed from the CommandComplete tag at the wire; never a status string).

pub fn db_execute(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    var params_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lsO", &pool_handle, &sql_c, &params_obj) == 0) return null;

    const sql = std.mem.span(sql_c);
    trace("db_execute: handle={d} sql={s}", .{ pool_handle, sql[0..@min(sql.len, 120)] });
    // A ROLLBACK ends a block lost with its connection, sending nothing.
    if (isRollbackStatement(sql) and endLostBlock(pool_handle)) return py.newInt(0);

    // Stack-first param extraction: 64 on stack, heap for more
    var stack_strs: [64]?[]const u8 = undefined;
    // bounded: 64 inline parameters of 64 bytes each; a longer value or a longer list goes to
    // the overflow buffer and then to the heap, both sized from the input - nothing is written
    // past this.
    var stack_bufs: [64][64]u8 = undefined;
    var pbufs = initParamBufs(params_obj, &stack_strs, &stack_bufs) orelse return null;
    defer pbufs.deinit();
    // bounded: 1 KB of inline overflow for parameter text; a value that needs more takes the
    // heap allocation beside it, sized from the value.
    var overflow_stack: [1024]u8 = undefined;
    var overflow_buf: []u8 = &overflow_stack;
    var overflow_pos: usize = 0;
    var overflow_heap: ?[]u8 = null;
    defer if (overflow_heap) |hb| allocator.free(hb);
    var param_count: usize = pbufs.count;
    extractParams(params_obj, pbufs.strs, pbufs.num_bufs, &param_count, &overflow_buf, &overflow_pos, &overflow_heap, &pbufs.sequences, &pbufs.jsonb) orelse return null;

    const acq = acquireConnByHandle(pool_handle) orelse {
        trace("db_execute: FAILED acquireConnByHandle handle={d} pool_count={d} sql={s}", .{ pool_handle, registeredPoolCount(), sql[0..@min(sql.len, 60)] });
        setNoConnError("Database connection unavailable");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Execute with prepared statement caching — the same statements the query
    // path caches. DDL and utility statements (CREATE, DROP, ALTER, SET,
    // BEGIN…) are NOT cached: they change the schema or the session, and a
    // prepared form of them buys nothing. A SELECT, WITH or VALUES sent
    // through execute (a `SELECT pg_notify($1, $2)`, an advisory lock) used to
    // be left out and paid Parse + Describe on every call: 39.3 us against
    // 32.4 us cached, one thread, loopback.
    const values = pbufs.strs[0..param_count];
    const stripped = std.mem.trimStart(u8, sql, " \t\n\r");
    const cacheable = std.ascii.startsWithIgnoreCase(stripped, "INSERT") or
        std.ascii.startsWithIgnoreCase(stripped, "UPDATE") or
        std.ascii.startsWithIgnoreCase(stripped, "DELETE") or
        std.ascii.startsWithIgnoreCase(stripped, "SELECT") or
        std.ascii.startsWithIgnoreCase(stripped, "WITH") or
        std.ascii.startsWithIgnoreCase(stripped, "VALUES");
    var prep_buf: PrepNameBuf = undefined;
    const prep_name_exec = if (cacheable) getPreparedName(sql, &prep_buf) else "";
    const cache_name_exec: ?[]const u8 = if (prep_name_exec.len > 0) prep_name_exec else null;
    // Inferred Parse-time param type OIDs so DML like
    // `DELETE ... WHERE id = ANY(ARRAY[$1,$2])` types its ints correctly.
    // bounded: 64 inferred parameter OIDs inline; a longer list takes the heap allocation
    // beside it, sized from the list.
    var oid_stack: [64]i32 = undefined;
    var poids = computeParamOids(sql, params_obj, &oid_stack, pbufs.jsonb.positions.items);
    defer poids.deinit();
    const opts = pg.Conn.QueryOpts{ .cache_name = cache_name_exec, .param_oids = poids.oids };

    // Another session's DDL (a deploy's ALTER on another node) can leave the
    // cached plan of this statement one the server refuses at Bind. The
    // query paths' one rule (`retriesWithFreshParse`): the plan is forgotten
    // either way, and the statement is sent once more with a fresh parse when
    // no block is open and it never ran. Only a statement that went out through the
    // extended protocol with a cached plan is a candidate: that is one
    // statement of the cacheable kinds, and the plan is what went stale. A
    // parameterless execute is a simple-protocol message -- possibly several
    // statements (`execute_script`), some already committed by the time a
    // later one fails -- that never used a cached plan; it is never re-sent.
    const rowcount: i64 = execStatement(conn, sql, values, opts) orelse retry: {
        if (values.len > 0 and cache_name_exec != null and retriesWithFreshParse(conn, cache_name_exec, sql)) {
            const fresh = pg.Conn.QueryOpts{ .param_oids = poids.oids };
            break :retry execStatement(conn, sql, values, fresh) orelse {
                setPgError(conn, "Execute failed", sql);
                return null;
            };
        }
        setPgError(conn, "Execute failed", sql);
        return null;
    };

    return py.newInt(rowcount);
}

// ── _db_get_last_columns() → list of column name strings ────────────────────
// Returns the column names from the most recent _db_query call.
// Called by PgZigCursor only when cursor.description is accessed.

pub fn db_get_last_columns(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    if (last_columns) |cols| {
        c.Py_IncRef(cols);
        return cols;
    }
    // No columns available — the empty description.
    return c.PyTuple_New(0);
}

// ── Batch execute ────────────────────────────────────────────────────────────
// Execute the same SQL with many parameter sets in batched wire protocol.
// Parse+Describe once, then N×(Bind+Execute) with Sync at batch boundaries.

const BATCH_FLUSH_SIZE: usize = 256 * 1024; // 256KB — flush batch threshold

/// _db_exec_many(pool_handle, sql, list_of_param_lists) → total_rowcount
/// Batched execute: single prepared statement, N parameter sets.
/// 10-100x faster than N individual execute() calls for bulk INSERT/UPDATE.
pub fn db_exec_many(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var pool_handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    var rows_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lsO", &pool_handle, &sql_c, &rows_obj) == 0) return null;

    const sql = std.mem.span(sql_c);
    const rows_list = rows_obj orelse {
        py.setError("rows_list is null", .{});
        return null;
    };

    const row_count_total: c.Py_ssize_t = c.PyList_Size(rows_list);
    if (row_count_total <= 0) return py.newInt(0);

    // Acquire connection
    const acq = acquireConnByHandle(pool_handle) orelse {
        setNoConnError("Database connection unavailable");
        return null;
    };
    const conn = acq.conn;
    defer releaseAcquired(acq);

    // Close any previous _batch statement, then prepare fresh: the Close goes
    // out in the prepare's own pipeline, ahead of its Parse. Named statements
    // persist across Sync boundaries (unnamed are discarded). Never a
    // DEALLOCATE: on a connection that has not prepared _batch yet that is an
    // ERROR, and inside the caller's transaction it aborted the transaction
    // (every statement after execute_many failed "current transaction is
    // aborted"). A Close of a name the server does not hold is not an error.
    conn.queueStatementClose("_batch") catch {
        py.setError("Out of memory queueing the batch statement's Close", .{});
        return null;
    };
    var stmt = pg.Stmt.init(conn, .{ .cache_name = "_batch" }) catch {
        py.setError("Failed to init statement", .{});
        return null;
    };
    // Free the statement's arena (and end the reader flow) on EVERY exit. The
    // old code only deinit'd on prepare failure, leaking the arena on the
    // success path and on every mid-batch error return — a per-call heap leak.
    defer stmt.deinit();
    stmt.prepare(sql, null) catch {
        setPgError(conn, "Batch prepare failed", sql);
        return null;
    };

    // Begin transaction if not already in one
    const was_idle = conn._state == .idle;
    if (was_idle) {
        conn.begin() catch {
            setPgError(conn, "BEGIN failed", sql);
            return null;
        };
    }

    var total_affected: i64 = 0;
    var batch_start: c.Py_ssize_t = 0;

    // Process rows in batches
    while (batch_start < row_count_total) {
        conn._buf.resetRetainingCapacity();

        var batch_count: c.Py_ssize_t = 0;

        // Fill batch up to BATCH_FLUSH_SIZE
        var row_idx = batch_start;
        while (row_idx < row_count_total) : (row_idx += 1) {
            // Rows and their parameters are read as strong references:
            // the lists are the caller's (the platform's `execute_many`
            // snapshots them, but this entry takes whatever it is given),
            // and a parameter is converted to text — Python, for anything
            // but a str — while it is in hand. A list that shrank under the
            // walk is refused by name; the borrowed read bound the null past
            // its end as SQL NULL, a value the caller never passed.
            const param_list = py.listGetRef(rows_list, row_idx) catch {
                if (c.PyErr_ExceptionMatches(c.PyExc_IndexError) != 0) {
                    c.PyErr_Clear();
                    py.setListResized("executemany", row_count_total);
                }
                if (was_idle) conn.rollback() catch {};
                return null;
            };
            defer c.Py_DecRef(param_list);
            if (c.PyList_Check(param_list) == 0) {
                py.setTypeError("executemany: row {d} is not a list of parameters", .{row_idx});
                if (was_idle) conn.rollback() catch {};
                return null;
            }
            const raw_param_count = c.PyList_Size(param_list);
            // bounded: PyList_Size of a list (checked just above) is non-negative.
            const param_count: usize = @intCast(raw_param_count);

            // Start new Bind message for this row
            stmt.startNewBind() catch {
                if (was_idle) conn.rollback() catch {};
                return null;
            };

            // Bind each parameter as text (nullable)
            for (0..param_count) |pi| {
                // checked: pi is below param_count, a Py_ssize_t read from this list.
                const param_obj = py.listGetRef(param_list, @intCast(pi)) catch {
                    if (c.PyErr_ExceptionMatches(c.PyExc_IndexError) != 0) {
                        c.PyErr_Clear();
                        py.setListResized("executemany", raw_param_count);
                    }
                    if (was_idle) conn.rollback() catch {};
                    return null;
                };
                defer c.Py_DecRef(param_obj);
                if (py.isNone(param_obj)) {
                    // NULL parameter
                    stmt.bind(@as(?[]const u8, null)) catch {
                        if (was_idle) conn.rollback() catch {};
                        return null;
                    };
                } else {
                    // Convert Python object to string
                    // bounded: 64 inline parameters of 64 bytes each; a longer value or a
                    // longer list goes to the overflow buffer and then to the heap, both sized
                    // from the input - nothing is written past this.
                    var str_buf: [64]u8 = undefined;
                    const val_str = pyObjToStr(param_obj, &str_buf) orelse {
                        if (was_idle) conn.rollback() catch {};
                        return null;
                    };
                    stmt.bind(val_str) catch {
                        if (was_idle) conn.rollback() catch {};
                        return null;
                    };
                }
            }

            // Write Bind+Execute (no Sync)
            const buf_size = stmt.finishBindExecuteNoSync() catch {
                if (was_idle) conn.rollback() catch {};
                return null;
            };
            batch_count += 1;

            // Flush batch if buffer exceeds threshold
            if (buf_size >= BATCH_FLUSH_SIZE) break;
        }

        // Write Sync and flush
        conn._buf.write(&.{ 'S', 0, 0, 0, 4 }) catch {
            if (was_idle) conn.rollback() catch {};
            return null;
        };
        // The round before (the prepare, BEGIN or the previous batch) is
        // answered and the server process idle: a cancel sent since reached
        // it idle and was dropped, so the batch is not sent. The earlier
        // batches are not left standing either: the transaction this call
        // opened is rolled back, and the caller's own transaction fails as a
        // cancel that took effect fails it (a COMMIT after the 57014 rolls
        // back, the next statement is 25P02) — never half the rows committed.
        pg.cancel.beforeNextRound(conn) catch {
            if (!was_idle) conn.failTransactionAfterRefusedRound();
            setPgError(conn, "Batch cancelled", sql);
            if (was_idle) conn.rollback() catch {};
            return null;
        };
        conn.write(conn._buf.string()) catch {
            if (was_idle) conn.rollback() catch {};
            setPgError(conn, "Batch flush failed", sql);
            return null;
        };

        // Read responses: batch_count × (BindComplete + CommandComplete)
        var bi: c.Py_ssize_t = 0;
        while (bi < batch_count) : (bi += 1) {
            // BindComplete ('2')
            const bind_msg = conn.read() catch {
                if (was_idle) conn.rollback() catch {};
                setPgError(conn, "Batch read BindComplete failed", sql);
                return null;
            };
            if (bind_msg.type != '2') {
                if (was_idle) conn.rollback() catch {};
                py.setError("Expected BindComplete, got '{c}'", .{bind_msg.type});
                return null;
            }

            // CommandComplete ('C') — the row count this statement reports
            const cc_msg = conn.read() catch {
                if (was_idle) conn.rollback() catch {};
                setPgError(conn, "Batch read CommandComplete failed", sql);
                return null;
            };
            if (cc_msg.type == 'C') {
                const count = commandCompleteCount(cc_msg.data) catch {
                    // The ReadyForQuery is unread and the batch's outcome is
                    // unknown: the connection is discarded (closing it ends
                    // any transaction this call opened) rather than reused.
                    conn._state = .fail;
                    py.setError(MALFORMED_COMMAND_TAG_MESSAGE ++ " [SQL: {s}]", .{sql[0..@min(sql.len, 200)]});
                    return null;
                };
                total_affected += count orelse 0;
            }
        }

        // ReadyForQuery ('Z')
        conn.readyForQuery() catch {
            if (was_idle) conn.rollback() catch {};
            return null;
        };

        batch_start = row_idx + 1;
    }

    // Commit if we started the transaction
    if (was_idle) {
        conn.commit() catch {
            conn.rollback() catch {};
            setPgError(conn, "COMMIT failed after batch", sql);
            return null;
        };
    }

    return py.newInt(total_affected);
}

/// What a caller reads when the server's CommandComplete tag names a counting
/// command but carries no well-formed count.
const MALFORMED_COMMAND_TAG_MESSAGE = "the server's CommandComplete tag carried no well-formed row count, so the statement's outcome is unknown";

/// The row count a CommandComplete payload ("INSERT 0 5\x00") reports: null
/// for a tag that carries none (`CREATE TABLE`, `BEGIN`), an error for a
/// counting command whose count is missing or malformed. Reading a malformed
/// count as 0 reported "no rows affected" for a statement whose outcome is
/// not known.
fn commandCompleteCount(data: []const u8) pg.CommandComplete.CountError!?i64 {
    const cc = pg.CommandComplete.parse(data) catch return error.MalformedCommandTag;
    return cc.rowsAffected();
}

/// Convert a Python object to a string slice for parameter binding.
/// Returns null if conversion fails.
fn pyObjToStr(obj: *c.PyObject, buf: *[64]u8) ?[]const u8 {
    // Fast path: already a string
    if (c.PyUnicode_Check(obj) != 0) {
        const cstr: [*c]const u8 = c.PyUnicode_AsUTF8(obj) orelse return null;
        return std.mem.span(cstr);
    }
    // Integer
    if (c.PyLong_Check(obj) != 0) {
        const val = c.PyLong_AsLongLong(obj);
        const written = std.mem.print(buf, "{d}", .{val}) catch return null;
        return written;
    }
    // Float
    if (c.PyFloat_Check(obj) != 0) {
        const val = c.PyFloat_AsDouble(obj);
        const written = std.mem.print(buf, "{d}", .{val}) catch return null;
        return written;
    }
    // Bool (must check before int since bool is subclass of int in Python)
    if (c.PyBool_Check(obj) != 0) {
        return if (obj == py.pyTrue()) "t" else "f";
    }
    // Fallback: call str() on the object
    const str_obj = c.PyObject_Str(obj) orelse return null;
    defer c.Py_DecRef(str_obj);
    const cstr: [*c]const u8 = c.PyUnicode_AsUTF8(str_obj) orelse return null;
    return std.mem.span(cstr);
}

// ── COPY protocol ────────────────────────────────────────────────────────────
// COPY TO STDOUT: returns all rows as a Python list of strings
// COPY FROM STDIN: accepts a Python list of strings (rows)

/// After a COPY error/abort, consume the server's remaining messages up to
/// ReadyForQuery ('Z') so the pinned connection is left in the same clean state
/// a successful COPY leaves it — reusable, not desynced with an undrained error
/// response + ReadyForQuery still in the socket (F11). A read failure means the
/// wire is dead, so mark the connection failed instead.
fn drainCopyToReady(conn: *pg.Conn) void {
    while (true) {
        const msg = conn.read() catch {
            conn._state = .fail;
            return;
        };
        if (msg.type == 'Z') return;
    }
}

/// A COPY FROM read that failed, reported with what the server said.
///
/// `Conn.read` turns the server's ErrorResponse into `error.PG` with the
/// message in `conn.err`, so the `'E'` arms of the COPY loops never see it:
/// a row the column refused (`invalid input syntax for type json`) surfaced
/// as "read error after CopyDone", and the connection was marked failed
/// although a ReadyForQuery was on its way. The server's message is the
/// answer; the ReadyForQuery is drained so the connection stays usable. Any
/// other error is a broken wire.
fn copyReadFailed(conn: *pg.Conn, err: anyerror, prefix: []const u8, sql: []const u8) void {
    if (err == error.PG) {
        drainCopyToReady(conn);
        setPgError(conn, prefix, sql);
        return;
    }
    conn._state = .fail;
    py.setError("{s}: {s} [SQL: {s}]", .{ prefix, @errorName(err), sql[0..@min(sql.len, 200)] });
}

/// _db_copy_to(pinned_handle, sql) → list of row strings
pub fn db_copy_to(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ls", &handle, &sql_c) == 0) return null;

    const sql = std.mem.span(sql_c);
    trace("db_copy_to: handle={d} sql={s}", .{ handle, sql[0..@min(sql.len, 80)] });

    const conn = pinnedConnForStatement(handle) orelse return null;
    defer pg.cancel.statementEnds();

    // Send the COPY SQL via simple query protocol
    // Query message: 'Q' + int32(len+4+1) + sql + \0
    sendSimpleQuery(conn, sql) catch {
        py.setError("COPY: failed to send query", .{});
        return null;
    };

    // Read response: expect CopyOutResponse ('H'), then CopyData ('d') messages, then CopyDone ('c')
    const result_list = c.PyList_New(0) orelse return null;

    while (true) {
        // A server error (a statement the server refused or cancelled, 57014)
        // arrives as `error.PG` with its ReadyForQuery behind it: drained, the
        // connection stays usable and the error says what the server said.
        // Anything else is a broken wire (`copyReadFailed`).
        const msg = conn.read() catch |err| {
            c.Py_DecRef(result_list);
            copyReadFailed(conn, err, "COPY TO failed", sql);
            return null;
        };

        switch (msg.type) {
            'H' => {
                // CopyOutResponse — server is ready to send data
                // data[0] = format (0=text, 1=binary), then column count + format codes
                continue;
            },
            'd' => {
                // CopyData — one row of data
                const py_row = py.newString(msg.data) orelse {
                    // Aborting mid-stream — drain the rest so the pinned conn
                    // isn't left desynced with pending CopyData/ReadyForQuery.
                    drainCopyToReady(conn);
                    c.Py_DecRef(result_list);
                    return null;
                };
                if (c.PyList_Append(result_list, py_row) != 0) {
                    c.Py_DecRef(py_row);
                    drainCopyToReady(conn);
                    c.Py_DecRef(result_list);
                    return null;
                }
                c.Py_DecRef(py_row);
            },
            'c' => {
                // CopyDone — all data sent
                continue;
            },
            'C' => {
                // CommandComplete — "COPY N"
                continue;
            },
            'Z' => {
                // ReadyForQuery — done
                break;
            },
            else => continue,
        }
    }

    return result_list;
}

/// _db_copy_from(pinned_handle, sql, rows_list) → row count
pub fn db_copy_from(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = -1;
    var sql_c: [*c]const u8 = null;
    var rows_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "lsO", &handle, &sql_c, &rows_obj) == 0) return null;

    const sql = std.mem.span(sql_c);
    trace("db_copy_from: handle={d} sql={s}", .{ handle, sql[0..@min(sql.len, 80)] });

    const conn = pinnedConnForStatement(handle) orelse return null;
    defer pg.cancel.statementEnds();

    // Send the COPY SQL via simple query protocol
    sendSimpleQuery(conn, sql) catch {
        py.setError("COPY: failed to send query", .{});
        return null;
    };

    // Read CopyInResponse ('G')
    while (true) {
        const msg = conn.read() catch |err| {
            copyReadFailed(conn, err, "COPY FROM failed", sql);
            return null;
        };
        switch (msg.type) {
            'G' => break, // CopyInResponse — ready for data
            'E' => {
                // ErrorResponse — a ReadyForQuery follows; drain it so the pinned
                // connection stays reusable (F11).
                drainCopyToReady(conn);
                py.setError("COPY FROM failed: server error", .{});
                return null;
            },
            else => continue,
        }
    }

    // Send CopyData messages for each row
    const rows_list = rows_obj orelse {
        py.setError("COPY: rows argument is null", .{});
        return null;
    };
    const row_count = c.PySequence_Size(rows_list);
    if (row_count < 0) {
        py.setError("COPY: rows must be a sequence", .{});
        return null;
    }

    // Batch CopyData rows into a 256 KiB buffer to amortize per-row syscalls.
    // Each row would otherwise cost 2 conn.write calls (header + body); at
    // hundreds of thousands of rows/sec that dominates throughput.
    const COPY_BATCH_BYTES: usize = 256 * 1024;
    var batch_buf: std.ArrayList(u8) = .empty;
    defer batch_buf.deinit(allocator);
    batch_buf.ensureTotalCapacity(allocator, COPY_BATCH_BYTES + 8192) catch {
        sendCopyFail(conn, "Out of memory");
        py.setError("COPY: out of memory for batch buffer", .{});
        return null;
    };

    var i: c.Py_ssize_t = 0;
    while (i < row_count) : (i += 1) {
        const py_row = c.PySequence_GetItem(rows_list, i) orelse {
            sendCopyFail(conn, "Failed to get row from Python list");
            py.setError("COPY: failed to get row {d}", .{i});
            return null;
        };
        defer c.Py_DecRef(py_row);

        var row_len: c.Py_ssize_t = 0;
        const row_ptr = c.PyUnicode_AsUTF8AndSize(py_row, &row_len) orelse {
            sendCopyFail(conn, "Row is not a string");
            py.setError("COPY: row {d} is not a string", .{i});
            return null;
        };
        const row_data = row_ptr[0..@intCast(row_len)];

        // Append CopyData frame: 'd' + int32(len+4) + data
        // bounded: the five bytes of a COPY protocol message header - one type byte and a four-
        // byte length.
        var header: [5]u8 = undefined;
        header[0] = 'd';
        std.mem.writeInt(u32, header[1..5], @intCast(row_data.len + 4), .big);
        // bounded: the five header bytes into a growable list; the only failure is the
        // allocator's, which the catch reports.
        batch_buf.appendSlice(allocator, &header) catch {
            sendCopyFail(conn, "Out of memory");
            py.setError("COPY: append header failed", .{});
            return null;
        };
        batch_buf.appendSlice(allocator, row_data) catch {
            sendCopyFail(conn, "Out of memory");
            py.setError("COPY: append body failed", .{});
            return null;
        };

        if (batch_buf.items.len >= COPY_BATCH_BYTES) {
            conn.write(batch_buf.items) catch {
                conn._state = .fail; // write failed mid-COPY — wire is unusable
                py.setError("COPY: failed to flush batch", .{});
                return null;
            };
            batch_buf.clearRetainingCapacity();
        }
    }

    // Flush any remaining batched rows.
    if (batch_buf.items.len > 0) {
        conn.write(batch_buf.items) catch {
            conn._state = .fail;
            py.setError("COPY: failed to flush final batch", .{});
            return null;
        };
        batch_buf.clearRetainingCapacity();
    }

    // Send CopyDone: 'c' + int32(4)
    sendCopyDone(conn) catch {
        conn._state = .fail;
        py.setError("COPY: failed to send CopyDone", .{});
        return null;
    };

    // Read CommandComplete + ReadyForQuery. The count is the one the server's
    // "COPY N" tag states; a COPY FROM that completes without one (no tag, a
    // tag for another command, a malformed count) has an unknown outcome and
    // is refused once the ReadyForQuery behind it is read, so the connection
    // stays reusable. It used to report 0 rows copied.
    var copied: ?i64 = null;
    var tag_malformed = false;
    while (true) {
        const msg = conn.read() catch |err| {
            copyReadFailed(conn, err, "COPY FROM failed after the data was sent", sql);
            return null;
        };
        switch (msg.type) {
            'C' => {
                if (commandCompleteCount(msg.data)) |count| {
                    if (count == null or !std.mem.startsWith(u8, msg.data, "COPY ")) {
                        tag_malformed = true;
                    } else {
                        copied = count;
                    }
                } else |_| {
                    tag_malformed = true;
                }
            },
            'Z' => break,
            'E' => {
                // ErrorResponse after data — drain the trailing ReadyForQuery so
                // the connection is reusable (F11).
                drainCopyToReady(conn);
                py.setError("COPY FROM failed: server error after data", .{});
                return null;
            },
            else => continue,
        }
    }

    if (tag_malformed or copied == null) {
        py.setError("COPY FROM: " ++ MALFORMED_COMMAND_TAG_MESSAGE ++ " [SQL: {s}]", .{sql[0..@min(sql.len, 200)]});
        return null;
    }
    return py.newInt(copied.?);
}

// ── LISTEN/NOTIFY ────────────────────────────────────────────────────────────

/// libpq-compatible default PostgreSQL user when a DSN omits it: $PGUSER, then
/// the OS login name ($USER), then "postgres". Hardcoding "postgres" broke
/// local/dev setups whose role is the OS user (e.g. Homebrew PostgreSQL has no
/// "postgres" role) — connections silently failed with
/// `role "postgres" does not exist`. Matches how psql/libpq resolve the user.
fn defaultPgUser() []const u8 {
    if (std.c.getenv("PGUSER")) |p| return std.mem.span(p);
    if (std.c.getenv("USER")) |p| return std.mem.span(p);
    return "postgres";
}

/// The dedicated LISTEN connection's target, read by the same parser the pool
/// uses (`dsn.zig`) so a listener connects to the database, as the user, with
/// the startup settings the app's pool does — and refuses, by name, the same
/// parameters the pool refuses. The listener thread holds it for its whole
/// life, so it owns every slice.
const ListenerDsn = conn_url.Target;

// ── Multiplexed LISTEN/NOTIFY ─────────────────────────────────────────────
//
// One listener CONNECTION + THREAD per DATABASE (keyed by connection string),
// LISTENing on many channels and demultiplexing NOTIFYs by channel name —
// replacing the old one-connection-and-thread-PER-CHANNEL model that scaled
// O(channels) (a chat app with 10k rooms → 10k threads + 10k PG connections).
// PostgreSQL tags every NotificationResponse with its channel, so a single
// connection can serve them all. This is now O(distinct databases).
//
// The listener thread owns the connection: it issues every LISTEN and UNLISTEN
// itself (fire-and-forget; the C/Z ack is consumed generically by the read
// loop, so there is no synchronous request/response to race against async
// NOTIFYs), a short read timeout lets it pick up channels registered or
// released since and observe shutdown, and a dropped connection self-heals by
// reconnecting and re-subscribing every channel still wanted. Registrants
// (`_db_listen`, `_db_unlisten`) only record what they want and queue the
// channel; the thread settles the queue against what it has written, so a
// release racing a re-registration of the same name ends in the state asked
// for last. PostgreSQL delivers a session only the channels it LISTENs on, so
// a process that releases what it no longer serves is not sent it.

// ── Listener observability (task #4) ────────────────────────────────────────
//
// The mux LISTEN thread runs detached with its own PyThreadState. Failures used
// to go to std.debug.print (raw stderr) with no path to Python. We now:
//   * bump lock-free metric counters (safe from the detached thread, no GIL);
//   * route the human-readable message through the framework logger via the
//     server.zig native-log bridge, acquiring the GIL through the thread's own
//     tstate. Every log site is reached with `ml.mutex` UNLOCKED — the
//     registration path (db_listen) holds the GIL then takes ml.mutex, so
//     taking the GIL while holding ml.mutex here would invert that order and
//     deadlock. muxConnect's connect/auth/timeout sites hold no lock; the
//     re-LISTEN-under-lock failure is counter-only for that reason.
// Registered once per process by the first listener thread to start, under a
// `metrics.Once`, so a second listener starting at the same moment waits for
// the handles rather than reading them before they are published.
var _dbl_metrics: metrics.Once = .{};
var _dbl_reconnects_counter: ?*metrics.DynCounter = null;
var _dbl_errors_counter: ?*metrics.DynCounter = null;
var _dbl_connected_gauge: ?*metrics.DynGauge = null;

fn registerDbListenerMetrics() void {
    @atomicStore(?*metrics.DynCounter, &_dbl_reconnects_counter, metrics.registerCounter(
        "hyperdjango_db_listener_reconnects_total",
        "PG LISTEN mux connection (re)connects.",
    ), .release);
    @atomicStore(?*metrics.DynCounter, &_dbl_errors_counter, metrics.registerCounter(
        "hyperdjango_db_listen_errors_total",
        "PG LISTEN mux errors (connect/auth/re-LISTEN/read/dropped notifications).",
    ), .release);
    @atomicStore(?*metrics.DynGauge, &_dbl_connected_gauge, metrics.registerGauge(
        "hyperdjango_db_listener_connected",
        "1 when the PG LISTEN mux connection is up, 0 when down.",
    ), .release);
}

fn initDbListenerMetrics() void {
    _dbl_metrics.run(registerDbListenerMetrics);
}

/// Tally one listener error.
pub fn noteListenerError() void {
    initDbListenerMetrics();
    if (@atomicLoad(?*metrics.DynCounter, &_dbl_errors_counter, .acquire)) |cnt| cnt.inc(1);
}

fn noteListenerReconnect() void {
    if (@atomicLoad(?*metrics.DynCounter, &_dbl_reconnects_counter, .acquire)) |cnt| cnt.inc(1);
}

fn setListenerConnected(up: bool) void {
    if (@atomicLoad(?*metrics.DynGauge, &_dbl_connected_gauge, .acquire)) |g| g.set(if (up) 1 else 0);
}

/// Log a listener event through the framework logger. Bumps the error counter
/// when `is_error`. MUST be called with `ml.mutex` UNLOCKED (see the ordering
/// note above) and with `tstate` being this thread's PyThreadState. The GIL is
/// acquired only for the duration of the Python call.
fn dbListenerLog(tstate: ?*py.PyThreadState, is_error: bool, comptime fmt: []const u8, args: anytype) void {
    if (is_error) noteListenerError();
    // bounded: a fixed prefix and a bounded log message; bufPrint refuses rather than writing a
    // partial line, and the catch says so explicitly.
    var buf: [512]u8 = undefined;
    // bounded: bufPrint refuses rather than overruns, and the catch reports that the message
    // was too long instead of printing part of it.
    const msg = std.mem.print(&buf, "db listener: " ++ fmt, args) catch "db listener: (message too long)";
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);
    server.emitNativeLog(if (is_error) .@"error" else .warning, msg);
}

/// One PostgreSQL channel a multiplexed listener serves.
///
/// Written under the listener's `mutex`. An entry — its key and its callback
/// — is removed only by the listener thread, and only once the channel is
/// neither wanted nor LISTENed on the wire, so a callback the listener thread
/// read under the lock stays valid while it calls it with the lock released,
/// and a name it holds between two lock acquisitions stays allocated.
const MuxChannel = struct {
    /// Where the channel's notifications go (an owned reference). Kept for
    /// the entry's life: a channel registered again while its entry exists
    /// keeps the callback it was first registered with.
    callback: *c.PyObject,
    /// A registrant wants the channel LISTENed: set by `db_listen`, cleared by
    /// `db_unlisten`. A notification is delivered only while it is set.
    wanted: bool,
    /// The listener thread has written LISTEN for the channel on its current
    /// connection and no UNLISTEN since. Written only by the listener thread.
    on_wire: bool,
    /// The name is queued in `dirty`.
    in_dirty: bool,
};

const MuxListener = struct {
    conn_str: []const u8, // registry key (owned)
    dsn: ListenerDsn, // owned
    mutex: py.Mutex = .{},
    running: bool = true,
    thread: ?std.Thread = null,
    // channel name (owned) -> its registration.
    channels: std.StringHashMapUnmanaged(MuxChannel) = .empty,
    /// Channels whose `wanted` and `on_wire` may disagree, for the listener
    /// thread to settle; the slices alias `channels` keys, each entry at most
    /// once. Every insertion into `channels` first makes room here for every
    /// entry, so queueing a name never allocates — which is what lets
    /// `db_unlisten` never fail and a reconnect re-queue everything.
    dirty: std.ArrayList([]const u8) = .empty,
    /// LISTEN and UNLISTEN statements written, across every connection the
    /// listener has had. Written by the listener thread under `mutex`.
    listens_sent: u64 = 0,
    unlistens_sent: u64 = 0,
    /// Statements written on the current connection that the server has not
    /// yet finished (one ReadyForQuery each, in order). Zero means the
    /// server's LISTEN list is what `on_wire` says. Written by the listener
    /// thread under `mutex`; reset with every connection.
    unanswered: u64 = 0,
    /// The listener holds an authenticated connection: set when one is opened,
    /// cleared the moment it is lost. While it is clear no channel is on the
    /// wire, so a readiness probe sees the outage instead of the LISTEN list
    /// the dead connection had. Written by the listener thread under `mutex`.
    connected: bool = false,
};

/// The listener's connection is gone (or about to be replaced): nothing is
/// LISTENed any more, so every channel is off the wire and queued for the next
/// connection's settle, and nothing written on the old one is unanswered.
/// Caller holds `ml.mutex`. Allocates nothing (see `MuxListener.dirty`).
fn muxLostConnectionLocked(ml: *MuxListener) void {
    ml.connected = false;
    ml.unanswered = 0;
    var it = ml.channels.iterator();
    while (it.next()) |entry| {
        entry.value_ptr.on_wire = false;
        muxMarkDirtyLocked(ml, entry.key_ptr.*, entry.value_ptr);
    }
}

/// `muxLostConnectionLocked`, taking the lock.
fn muxLostConnection(ml: *MuxListener) void {
    ml.mutex.lockDetaching();
    defer ml.mutex.unlock();
    muxLostConnectionLocked(ml);
}

/// Queue `key`'s entry for the listener thread to settle. Caller holds
/// `ml.mutex`. Allocates nothing (see `MuxListener.dirty`).
fn muxMarkDirtyLocked(ml: *MuxListener, key: []const u8, entry: *MuxChannel) void {
    if (entry.in_dirty) return;
    // bounded: `dirty` holds each entry of `channels` at most once and every insertion into
    // `channels` reserves room for all of them first, so there is room for this one.
    ml.dirty.appendAssumeCapacity(key);
    entry.in_dirty = true;
}

var mux_listeners: std.StringHashMapUnmanaged(*MuxListener) = .empty;
var mux_mutex: py.Mutex = .{};

const MUX_READ_TIMEOUT_MS: u32 = 250;
const MUX_RECONNECT_DELAY_NS: u64 = 1 * std.time.ns_per_s;

/// PostgreSQL keeps 63 bytes of an identifier (NAMEDATALEN - 1): a longer
/// channel name LISTENs on its truncation while `pg_notify()` refuses it, so
/// the two never meet. The listener refuses such a name, and an empty one, by
/// name instead of listening on something that can never be notified.
pub const PG_CHANNEL_NAME_MAX: usize = 63;

/// Raise a ValueError naming `verb` and the bound when `channel` is not a
/// channel name PostgreSQL keeps whole. True when it raised.
fn refuseChannelName(comptime verb: []const u8, channel: []const u8) bool {
    if (channel.len != 0 and channel.len <= PG_CHANNEL_NAME_MAX) return false;
    py.setValueError(verb ++ ": a channel name is 1 to {d} bytes (PostgreSQL keeps no more of an identifier); got {d}", .{ PG_CHANNEL_NAME_MAX, channel.len });
    return true;
}

/// _db_listen(conn_string, channel, callback) → 0
/// Registers `channel`→`callback` on the shared (per-database) multiplexed
/// listener, creating and starting it on first use for that connection string.
/// The int return is legacy/unused (the Python layer tracks channels itself).
/// A channel already registered — even one `_db_unlisten` released whose
/// UNLISTEN the listener has not settled yet — keeps the callback it was first
/// registered with and is wanted again.
pub fn db_listen(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_str_c: [*c]const u8 = null;
    var channel_c: [*c]const u8 = null;
    var callback: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "ssO", &conn_str_c, &channel_c, &callback) == 0) return null;

    const conn_str = std.mem.span(conn_str_c);
    const channel = std.mem.span(channel_c);
    if (refuseChannelName("LISTEN", channel)) return null;
    // The LISTEN connection carries the transport settings as they resolve now.
    if (!pullSocketSettings()) return null;

    // Parse the DSN up front, while this thread holds its thread state and
    // the Python string, so a bad DSN raises cleanly (the listener thread has
    // no path back to Python) — and before any lock: nothing Python runs under
    // `mux_mutex` or a listener's `mutex`, which the listener threads take.
    // Every failure below is decided under the locks and raised after them.
    var refusal: conn_url.Refusal = .{};
    var target = conn_url.parse(allocator, conn_str, .{}, defaultPgUser(), &refusal) catch |err| {
        raiseUrlRefusal("LISTEN: ", .runtime_error, err, &refusal, conn_str);
        return null;
    };
    // Handed to a new listener below, or freed here when one already serves
    // this connection string.
    var target_owned = true;
    defer if (target_owned) target.deinit();

    // The registry keeps its own reference to the callback; taken here, and
    // handed back below when the channel was already registered or could not
    // be.
    const cb = callback.?;
    c.Py_IncRef(cb);
    var cb_kept = false;
    defer if (!cb_kept) c.Py_DecRef(cb);

    const Failure = enum { none, alloc, registry, spawn, no_memory, channel_registry };
    var failure: Failure = .none;
    registered: {
        // The database's listener, created and started on first use. A
        // listener lives for the process (module_cleanup only stops its
        // thread), so the pointer outlives `mux_mutex`, which is released
        // before the listener's own lock is taken: the two are never held
        // together here.
        const ml: *MuxListener = found: {
            mux_mutex.lock();
            defer mux_mutex.unlock();
            break :found mux_listeners.get(conn_str) orelse blk: {
                const new_ml = allocator.create(MuxListener) catch {
                    failure = .alloc;
                    break :registered;
                };
                const conn_owned = allocator.dupe(u8, conn_str) catch {
                    allocator.destroy(new_ml);
                    failure = .alloc;
                    break :registered;
                };
                // The listener owns the target from here; every failure below frees
                // it through `new_ml.dsn`, the one copy that is live.
                new_ml.* = .{ .conn_str = conn_owned, .dsn = target };
                target_owned = false;
                mux_listeners.put(allocator, conn_owned, new_ml) catch {
                    allocator.free(conn_owned);
                    new_ml.dsn.deinit();
                    allocator.destroy(new_ml);
                    failure = .registry;
                    break :registered;
                };
                new_ml.thread = std.Thread.spawn(.{}, muxListenerThread, .{new_ml}) catch {
                    _ = mux_listeners.remove(conn_owned);
                    allocator.free(conn_owned);
                    new_ml.dsn.deinit();
                    allocator.destroy(new_ml);
                    failure = .spawn;
                    break :registered;
                };
                break :blk new_ml;
            };
        };

        // Register the channel + callback (idempotent per channel).
        ml.mutex.lockDetaching();
        defer ml.mutex.unlock();
        if (ml.channels.getEntry(channel)) |entry| {
            // Registered already. If `_db_unlisten` released it and the
            // listener has not dropped the entry yet, it is wanted again —
            // with the callback the entry holds.
            if (!entry.value_ptr.wanted) {
                entry.value_ptr.wanted = true;
                muxMarkDirtyLocked(ml, entry.key_ptr.*, entry.value_ptr);
            }
        } else {
            // Room in the queue for every entry, this one included, is taken
            // BEFORE the channel is registered, so the registration cannot then
            // fail halfway. The queue append used to come after and swallow its
            // failure on the belief that the next reconnect would subscribe the
            // channel from the map — but a reconnect happens only when the
            // connection breaks, so on a healthy one the channel was
            // registered, reported as listening, and never LISTENed: its
            // notifications were never delivered and nothing said so.
            ml.dirty.ensureTotalCapacity(allocator, ml.channels.count() + 1) catch {
                failure = .no_memory;
                break :registered;
            };
            const chan_owned = allocator.dupe(u8, channel) catch {
                failure = .alloc;
                break :registered;
            };
            ml.channels.put(allocator, chan_owned, .{
                .callback = cb,
                .wanted = true,
                .on_wire = false,
                .in_dirty = false,
            }) catch {
                allocator.free(chan_owned);
                failure = .channel_registry;
                break :registered;
            };
            cb_kept = true;
            // Queue the LISTEN into the room reserved above.
            muxMarkDirtyLocked(ml, chan_owned, ml.channels.getPtr(chan_owned).?);
        }
    }

    switch (failure) {
        .none => return py.newInt(0),
        .alloc => py.setError("LISTEN: allocation failed", .{}),
        .registry => py.setError("LISTEN: registry allocation failed", .{}),
        .spawn => py.setError("LISTEN: failed to spawn listener thread", .{}),
        .no_memory => _ = c.PyErr_NoMemory(),
        .channel_registry => py.setError("LISTEN: channel registration failed", .{}),
    }
    return null;
}

/// The listener serving `conn_str`, or null when none was ever started.
/// Listeners live for the process, so the pointer outlives `mux_mutex`.
fn muxListenerFor(conn_str: []const u8) ?*MuxListener {
    mux_mutex.lock();
    defer mux_mutex.unlock();
    return mux_listeners.get(conn_str);
}

/// _db_unlisten(conn_string, channel) → bool
/// Stops delivering `channel`'s notifications at once and has the listener
/// thread write its UNLISTEN, after which PostgreSQL stops sending them to
/// this process. True when the channel was wanted. Allocates nothing: the
/// room to queue the UNLISTEN was taken when the channel was registered.
///
/// Safe against a notification being delivered on the listener thread (the
/// callback is released by that thread, after its last call) and against a
/// `_db_listen` of the same name racing it: both only set the entry's wanted
/// state under the listener's lock and queue it, and the listener thread,
/// the only writer of the wire, settles the LAST state — LISTEN, UNLISTEN, or
/// nothing when the two cancelled out before it looked.
pub fn db_unlisten(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_str_c: [*c]const u8 = null;
    var channel_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ss", &conn_str_c, &channel_c) == 0) return null;
    const channel = std.mem.span(channel_c);
    if (refuseChannelName("UNLISTEN", channel)) return null;

    var was_wanted = false;
    if (muxListenerFor(std.mem.span(conn_str_c))) |ml| {
        ml.mutex.lockDetaching();
        defer ml.mutex.unlock();
        if (ml.channels.getEntry(channel)) |entry| {
            if (entry.value_ptr.wanted) {
                entry.value_ptr.wanted = false;
                was_wanted = true;
                muxMarkDirtyLocked(ml, entry.key_ptr.*, entry.value_ptr);
            }
        }
    }
    return if (was_wanted) py.pyTrue() else py.pyFalse();
}

/// _db_listener_stats(conn_string) → (wanted, on_wire, listens_sent, unlistens_sent, unanswered, disagreeing, missing, connected) | None
/// What the listener for `conn_string` holds: the channels registrants want,
/// the channels LISTENed on its current connection, the LISTEN and UNLISTEN
/// statements it has written across all its connections, how many of those
/// on the current connection the server has not finished yet, how many
/// channels are wanted and not on the wire or on it and not wanted, how many
/// are wanted and not on the wire (what a NOTIFY would miss), and whether it
/// holds a connection at all (0/1). None when no listener was ever started for
/// that connection string.
pub fn db_listener_stats(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var conn_str_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "s", &conn_str_c) == 0) return null;
    const ml = muxListenerFor(std.mem.span(conn_str_c)) orelse return py.pyNone();
    var wanted: u64 = 0;
    var on_wire: u64 = 0;
    var listens: u64 = 0;
    var unlistens: u64 = 0;
    var unanswered: u64 = 0;
    var disagreeing: u64 = 0;
    var missing: u64 = 0;
    var connected: u64 = 0;
    {
        ml.mutex.lockDetaching();
        defer ml.mutex.unlock();
        var it = ml.channels.valueIterator();
        while (it.next()) |entry| {
            if (entry.wanted) wanted += 1;
            if (entry.on_wire) on_wire += 1;
            if (entry.wanted != entry.on_wire) disagreeing += 1;
            if (entry.wanted and !entry.on_wire) missing += 1;
        }
        listens = ml.listens_sent;
        unlistens = ml.unlistens_sent;
        unanswered = ml.unanswered;
        connected = @intFromBool(ml.connected);
    }
    return c.Py_BuildValue(
        "(KKKKKKKK)",
        @as(c_ulonglong, wanted),
        @as(c_ulonglong, on_wire),
        @as(c_ulonglong, listens),
        @as(c_ulonglong, unlistens),
        @as(c_ulonglong, unanswered),
        @as(c_ulonglong, disagreeing),
        @as(c_ulonglong, missing),
        @as(c_ulonglong, connected),
    );
}

/// Open + authenticate the listener connection, arm the read timeout, and
/// (re)subscribe every registered channel. Returns null on any failure so the
/// caller can back off and retry (self-healing reconnect).
fn muxConnect(ml: *MuxListener, tstate: ?*py.PyThreadState) ?pg.Listener {
    // The LISTEN connection is chosen and carried exactly as a pool's is: the
    // same hosts in the same order, the same TLS, the same session
    // attributes, the same deadline over name lookup, TLS and startup. Its
    // TLS context is its own, built only if the server agrees to TLS, and
    // lives only as long as the connect (the TLS session keeps its own
    // reference to it). A context that could not be built fails the connect
    // and is logged with it, naming the file TLS could not use.
    var tls_source = pg.tls.Source.init(allocator, ml.dsn.tls);
    defer tls_source.deinit();
    var listener = pg.Listener.openAndAuth(allocator, .{
        .hosts = ml.dsn.hosts,
        .tls = ml.dsn.tls,
        .gss = ml.dsn.gss,
        .target_session_attrs = ml.dsn.target_session_attrs,
        .load_balance_hosts = ml.dsn.load_balance_hosts,
    }, .{
        .username = ml.dsn.username,
        .database = ml.dsn.database,
        .password = ml.dsn.password,
        .startup_parameters = ml.dsn.params,
        .channel_binding = ml.dsn.tls.channel_binding,
    }, if (tls_source.enabled()) &tls_source else null) catch |err| {
        const why = pg.tls.takeFailure();
        // The target as the one redactor renders it, last (`DSN_LABEL`): the
        // host, user and database are parts of the connection string, and a
        // malformed one can carry a credential in any of them.
        const safe = redactDsn(allocator, ml.conn_str);
        defer safe.deinit(allocator);
        dbListenerLog(tstate, true, "connect failed err={} {s}" ++ DSN_LABEL ++ "{s}", .{ err, if (why) |*w| w.text() else "", safe.text });
        return null;
    };
    listener.setReadTimeout(MUX_READ_TIMEOUT_MS) catch |err| {
        dbListenerLog(tstate, true, "setReadTimeout failed err={}", .{err});
        listener.deinit();
        return null;
    };
    // Nothing is LISTENed on a fresh connection. Every registered channel is
    // marked off the wire and queued, and the listener loop's next settle
    // LISTENs the wanted ones and drops the rest — the statements are written
    // there, with `ml.mutex` released (see muxSettle). Queueing allocates
    // nothing (see `MuxListener.dirty`).
    {
        ml.mutex.lockDetaching();
        defer ml.mutex.unlock();
        muxLostConnectionLocked(ml);
        ml.connected = true;
    }
    return listener;
}

/// A statement the listener thread settled on for one channel.
const MuxStatement = struct { name: []const u8, listen: bool };
/// A channel entry dropped from the registry, to release off the lock.
const MuxDropped = struct { name: []const u8, callback: *c.PyObject };

/// Bring the wire in line with what registrants want, for every queued
/// channel: LISTEN a wanted channel that is not on the wire, UNLISTEN one on
/// the wire that is no longer wanted, and drop the entry of one that is
/// neither. Runs on the listener thread, the only writer of the wire and the
/// only remover of entries.
///
/// The statements are written with `ml.mutex` released: `db_listen` and
/// `db_unlisten` take it on attached Python threads, and a write waiting on
/// the wire must never hold it — the attached thread would wait on the lock
/// for as long as the wire does. The names written alias entry keys, which
/// stay allocated because only this thread frees them. A registrant that
/// changes a channel while its statement is on the way queues it again, and
/// the next settle writes the correction. Dropped callbacks are released with
/// the thread's own thread state, after the lock.
///
/// Returns false when a write failed: the caller reconnects, and the fresh
/// connection queues every channel again.
fn muxSettle(
    ml: *MuxListener,
    l: *pg.Listener,
    tstate: ?*py.PyThreadState,
    statements: *std.ArrayList(MuxStatement),
    dropped: *std.ArrayList(MuxDropped),
) bool {
    statements.clearRetainingCapacity();
    dropped.clearRetainingCapacity();
    {
        ml.mutex.lockDetaching();
        defer ml.mutex.unlock();
        const queued = ml.dirty.items.len;
        if (queued == 0) return true;
        // One statement per queued channel at most, and each queued entry is
        // dropped at most once this round. The lists are this thread's and
        // allocation takes no Python; a failure leaves the queue as it is for
        // the next round.
        statements.ensureTotalCapacity(allocator, queued) catch {
            noteListenerError();
            return true;
        };
        dropped.ensureTotalCapacity(allocator, queued) catch {
            noteListenerError();
            return true;
        };
        for (ml.dirty.items) |name| {
            // Every queued name has its entry: entries are dropped only here,
            // and only once off the queue.
            const entry = ml.channels.getPtr(name).?;
            entry.in_dirty = false;
            if (entry.wanted != entry.on_wire) {
                statements.appendAssumeCapacity(.{ .name = name, .listen = entry.wanted });
            } else if (!entry.wanted) {
                dropped.appendAssumeCapacity(.{ .name = name, .callback = entry.callback });
                _ = ml.channels.remove(name);
            }
        }
        ml.dirty.clearRetainingCapacity();
    }

    var written: usize = 0;
    for (statements.items) |st| {
        const sent = if (st.listen) l.sendListen(st.name) else l.sendUnlisten(st.name);
        sent catch break;
        written += 1;
    }

    {
        ml.mutex.lockDetaching();
        defer ml.mutex.unlock();
        ml.unanswered += written;
        for (statements.items[0..written]) |st| {
            if (st.listen) ml.listens_sent += 1 else ml.unlistens_sent += 1;
            const entry = ml.channels.getPtr(st.name).?;
            entry.on_wire = st.listen;
            // Unwanted and now off the wire: dropped, unless a registrant has
            // queued it again meanwhile (then the next settle decides).
            if (!entry.wanted and !entry.on_wire and !entry.in_dirty) {
                dropped.appendAssumeCapacity(.{ .name = st.name, .callback = entry.callback });
                _ = ml.channels.remove(st.name);
            }
        }
    }

    if (dropped.items.len != 0) {
        py.PyEval_AcquireThread(tstate);
        if (!module_shutting_down.load(.acquire)) {
            for (dropped.items) |d| c.Py_DecRef(d.callback);
        }
        py.PyEval_ReleaseThread(tstate);
        for (dropped.items) |d| allocator.free(d.name);
    }
    return written == statements.items.len;
}

fn muxListenerThread(ml: *MuxListener) void {
    // Python thread state for callback calls. PyInterpreterState_Main (NOT
    // _Get) because this std.Thread has no tstate yet.
    const interp = py.PyInterpreterState_Main();
    const tstate = py.PyThreadState_New(interp);

    initDbListenerMetrics();

    var listener: ?pg.Listener = null;
    // The settle step's working lists, this thread's for its life.
    var statements: std.ArrayList(MuxStatement) = .empty;
    var dropped: std.ArrayList(MuxDropped) = .empty;
    defer {
        if (listener) |*l| l.deinit();
        setListenerConnected(false); // thread exiting → not connected
        muxLostConnection(ml);
        statements.deinit(allocator);
        dropped.deinit(allocator);
    }

    while (@atomicLoad(bool, &ml.running, .monotonic)) {
        if (listener == null) {
            listener = muxConnect(ml, tstate) orelse {
                if (!@atomicLoad(bool, &ml.running, .monotonic)) break;
                py.sleep(MUX_RECONNECT_DELAY_NS);
                continue;
            };
            // Fresh connection established (initial connect or self-healing
            // reconnect): tally it and mark the listener up.
            noteListenerReconnect();
            setListenerConnected(true);
        }
        const l = &listener.?;

        // Write the LISTENs and UNLISTENs registrants queued (no network I/O
        // under the lock).
        if (!muxSettle(ml, l, tstate, &statements, &dropped)) {
            // muxSettle released the mutex, so GIL-logging is safe.
            dbListenerLog(tstate, true, "LISTEN/UNLISTEN write failed; reconnecting", .{});
            setListenerConnected(false);
            muxLostConnection(ml);
            l.deinit();
            listener = null;
            continue; // reconnect + re-subscribe
        }

        switch (l.nextDemux()) {
            .notification => |notif| {
                // Look up the callback under the lock (no GIL held), then call
                // it with the GIL. Only this thread drops an entry and releases
                // its callback, so the pointer stays valid after the lock. A
                // channel no longer wanted is not delivered: its notifications
                // can still arrive between `_db_unlisten` and the server reading
                // the UNLISTEN, and they have nobody to go to.
                ml.mutex.lockDetaching();
                const cb: ?*c.PyObject = if (ml.channels.get(notif.channel)) |entry|
                    (if (entry.wanted) entry.callback else null)
                else
                    null;
                ml.mutex.unlock();
                if (cb) |callback| {
                    py.PyEval_AcquireThread(tstate);
                    const py_channel = py.newString(notif.channel);
                    const py_payload = py.newString(notif.payload);
                    if (py_channel != null and py_payload != null) {
                        const result = c.PyObject_CallFunctionObjArgs(callback, py_channel, py_payload, @as(?*c.PyObject, null));
                        // GIL is held here → route the callback's traceback through
                        // the framework logger (same bridge as the HTTP path)
                        // instead of dumping to raw fd 2.
                        if (result) |r| c.Py_DecRef(r) else server.reportNativeError("db listener callback");
                    }
                    if (py_channel) |p| c.Py_DecRef(p);
                    if (py_payload) |p| c.Py_DecRef(p);
                    py.PyEval_ReleaseThread(tstate);
                }
            },
            .ready_for_query => {
                // The server finished the oldest statement still unanswered.
                ml.mutex.lockDetaching();
                ml.unanswered -|= 1;
                ml.mutex.unlock();
            },
            .other => {},
            .pg_error => |data| {
                dbListenerLog(tstate, true, "PG error: {s}", .{data});
            },
            .timed_out => {}, // benign — loop to check pending + running
            .closed => {
                dbListenerLog(tstate, true, "connection closed; reconnecting", .{});
                setListenerConnected(false);
                muxLostConnection(ml);
                l.deinit();
                listener = null;
                if (@atomicLoad(bool, &ml.running, .monotonic)) {
                    py.sleep(MUX_RECONNECT_DELAY_NS);
                }
            },
        }
    }

    // Clean up thread state — guard Py_DecRef against Python finalization.
    py.PyEval_AcquireThread(tstate);
    if (!module_shutting_down.load(.acquire)) {
        var it = ml.channels.valueIterator();
        while (it.next()) |entry| c.Py_DecRef(entry.callback);
    }
    py.PyThreadState_Clear(tstate);
    py.PyThreadState_DeleteCurrent();
}

fn sendSimpleQuery(conn: *pg.Conn, sql: []const u8) !void {
    // Simple query protocol: 'Q' + int32(len) + sql + \0
    // The message-length field is an int32 and the SQL came from a Python
    // string, so @intCast of a statement past two gigabytes produced a negative
    // length that PostgreSQL reads as the start of the next field - protocol
    // corruption inside a well-formed frame.
    const payload_len: u32 = try pg.types.wireLenU32(sql.len + 5); // 4 (length field) + sql.len + 1 (null terminator)
    // bounded: the five bytes of a COPY protocol message header - one type byte and a four-byte
    // length.
    var header: [5]u8 = undefined;
    header[0] = 'Q';
    std.mem.writeInt(u32, header[1..5], payload_len, .big);
    try conn.write(&header);
    try conn.write(sql);
    try conn.write(&[_]u8{0});
}

fn sendCopyData(conn: *pg.Conn, data: []const u8) !void {
    // CopyData message: 'd' + int32(len+4) + data
    // bounded: the five bytes of a COPY protocol message header - one type byte and a four-byte
    // length.
    var header: [5]u8 = undefined;
    header[0] = 'd';
    std.mem.writeInt(u32, header[1..5], try pg.types.wireLenU32(data.len + 4), .big);
    try conn.write(&header);
    try conn.write(data);
}

fn sendCopyDone(conn: *pg.Conn) !void {
    // CopyDone: 'c' + int32(4)
    // bounded: the five bytes of a COPY protocol message header - one type byte and a four-byte
    // length.
    var msg: [5]u8 = undefined;
    msg[0] = 'c';
    std.mem.writeInt(u32, msg[1..5], 4, .big);
    try conn.write(&msg);
}

fn sendCopyFail(conn: *pg.Conn, reason: []const u8) void {
    // CopyFail: 'f' + int32(len+5) + reason + \0
    // bounded: the five bytes of a COPY protocol message header - one type byte and a four-byte
    // length.
    var header: [5]u8 = undefined;
    header[0] = 'f';
    // A reason too large for the protocol's length field is reported as a
    // failure to send rather than written with a wrapped length.
    const fail_len = pg.types.wireLenU32(reason.len + 5) catch {
        conn._state = .fail;
        return;
    };
    std.mem.writeInt(u32, header[1..5], fail_len, .big);
    conn.write(&header) catch {
        conn._state = .fail;
        return;
    };
    conn.write(reason) catch {
        conn._state = .fail;
        return;
    };
    conn.write(&[_]u8{0}) catch {
        conn._state = .fail;
        return;
    };
    // The server answers CopyFail with ErrorResponse + ReadyForQuery. Drain both
    // so the pinned connection is left reusable rather than desynced (F11).
    drainCopyToReady(conn);
}

// ── Tests ──────────────────────────────────────────────────────────────────

test "wireCount refuses a count the payload cannot hold" {
    // Every count in a binary column value is an i32 the SERVER chose. A
    // negative one used to reach `@intCast`, which is about eighteen
    // quintillion in ReleaseFast; that number then went into an
    // `offset + len > data.len` test, which WRAPS and passes, and from there
    // into a slice expression reading far past the payload.
    try std.testing.expectEqual(@as(?usize, 0), wireCount(0, 10));
    try std.testing.expectEqual(@as(?usize, 5), wireCount(5, 10));
    // The boundary itself is allowed: a value that exactly fills its payload.
    try std.testing.expectEqual(@as(?usize, 10), wireCount(10, 10));
    // One past it is not.
    try std.testing.expect(wireCount(11, 10) == null);
    // And neither is any negative length, however it is spelled.
    try std.testing.expect(wireCount(-1, 10) == null);
    try std.testing.expect(wireCount(-1, std.math.maxInt(usize)) == null);
    try std.testing.expect(wireCount(std.math.minInt(i32), 10) == null);
    // A length that is positive but absurd is refused by the same test, which
    // is the case a bare `@intCast` would have accepted happily.
    try std.testing.expect(wireCount(std.math.maxInt(i32), 10) == null);
}

test "clientSqlstate: a refused bind is a data exception, memory is resources, the rest is the connection" {
    // A statement that failed with no server error carries the client code the
    // Python driver classifies by: a parameter the encoder refused (by
    // position, or by a sentence alone) is 22000 → DataError; running out of
    // memory is 53200 → OperationalError; anything else on this side of the
    // wire is the connection failing, 08006 → OperationalError.
    var by_index: pg.types.BindFailure = .{ .param_index = 0, .err_name = "Overflow", .dirty = true };
    try std.testing.expectEqualStrings(SQLSTATE_BIND_REFUSED, clientSqlstate(&by_index));

    var by_sentence: pg.types.BindFailure = .{ .dirty = true };
    const why = "a jsonb document holds JSON values only";
    @memcpy(by_sentence.text[0..why.len], why);
    by_sentence.text_len = why.len;
    try std.testing.expectEqualStrings(SQLSTATE_BIND_REFUSED, clientSqlstate(&by_sentence));

    var oom: pg.types.BindFailure = .{ .err_name = "OutOfMemory", .dirty = true };
    try std.testing.expectEqualStrings(SQLSTATE_OUT_OF_MEMORY, clientSqlstate(&oom));

    var socket: pg.types.BindFailure = .{ .err_name = "ConnectionResetByPeer", .dirty = true };
    try std.testing.expectEqualStrings(SQLSTATE_CONNECTION_FAILURE, clientSqlstate(&socket));

    var nothing: pg.types.BindFailure = .{};
    try std.testing.expectEqualStrings(SQLSTATE_CONNECTION_FAILURE, clientSqlstate(&nothing));
}

test "commandCompleteCount: a counting tag's malformed count is refused, a countless tag is null" {
    // The batch execute and COPY FROM read these payloads (tag + NUL). A
    // malformed count used to parse as 0 — "no rows affected" for a statement
    // whose outcome is unknown.
    const E = error.MalformedCommandTag;
    const expectCount = struct {
        fn f(expected: ?i64, payload: []const u8) !void {
            try std.testing.expectEqual(expected, try commandCompleteCount(payload));
        }
    }.f;
    try expectCount(1, "INSERT 0 1\x00");
    try expectCount(5, "INSERT 0 5\x00");
    try expectCount(0, "UPDATE 0\x00");
    try expectCount(9392, "DELETE 9392\x00");
    try expectCount(3, "MERGE 3\x00");
    try expectCount(7, "SELECT 7\x00");
    try expectCount(2, "MOVE 2\x00");
    try expectCount(4, "FETCH 4\x00");
    try expectCount(1000, "COPY 1000\x00");
    try expectCount(std.math.maxInt(i64), "UPDATE 9223372036854775807\x00");
    // Tags that carry no count answer null, which callers read as 0 affected.
    try expectCount(null, "CREATE TABLE\x00");
    try expectCount(null, "BEGIN\x00");
    try expectCount(null, "SET\x00");
    try expectCount(null, "DROP ROLE\x00");
    try expectCount(null, "CREATE TABLE 5\x00");
    // A counting command whose count is missing or malformed.
    const malformed = [_][]const u8{
        "UPDATE\x00",                      "UPDATE \x00",                    "UPDATE x\x00",
        "UPDATE -1\x00",                   "UPDATE +1\x00",                  "UPDATE 1_0\x00",
        "UPDATE 1 \x00",                   "UPDATE 1x\x00",                  "UPDATE  1\x00",
        "DELETE 99999999999999999999\x00", "UPDATE 9223372036854775808\x00", "INSERT 1\x00",
        "INSERT 0\x00",                    "INSERT x 1\x00",                 "INSERT 0 \x00",
        "COPY\x00",                        "COPY abc\x00",                   "SELECT 1 2\x00",
        // Not a NUL-terminated tag at all.
        "UPDATE 1",                        "",
    };
    for (malformed) |payload| {
        try std.testing.expectError(E, commandCompleteCount(payload));
    }
}

test "initDbListenerMetrics: registers counters/gauge once, idempotent" {
    // The first call runs the registration and wires the metric handles; a
    // second call is a no-op (the Once is done). Best-effort: if the shared
    // registry is full, the handles stay null and there is nothing to assert.
    initDbListenerMetrics();
    const r1 = _dbl_reconnects_counter;
    const e1 = _dbl_errors_counter;
    const g1 = _dbl_connected_gauge;
    initDbListenerMetrics(); // must not re-register or swap the pointers
    try std.testing.expectEqual(r1, _dbl_reconnects_counter);
    try std.testing.expectEqual(e1, _dbl_errors_counter);
    try std.testing.expectEqual(g1, _dbl_connected_gauge);

    // The gauge set/counter inc paths are pointer-safe when wired.
    if (_dbl_connected_gauge) |gg| {
        gg.set(1);
        gg.set(0);
    }
    if (_dbl_reconnects_counter) |cc| cc.inc(1);
}

// ── Pinned-slot concurrency regression (R9) ──────────────────────────────────
// Stresses the free-threaded pinned_slots array: many OS threads concurrently
// claim / read / free slots. Exercises the atomic CAS-claim + publish + free
// mechanics directly (pinnedClaimSlot / pinnedLive / pinnedFreeSlot never
// dereference the connection, so fake, never-dereferenced pointers stand in for
// real *pg.Conn). Guards against the hazards the design targets:
//   (a) realloc UAF — impossible now (fixed, non-reallocating array);
//   (b) TOCTOU lost-slot / double-handle — two threads claiming one index;
//   (c) release-vs-claim leaving a leaked LIVE state or orphaned conn;
//   (d) a released handle reaching the slot's next occupant — every thread's
//       stale handle is read and released again while the other threads are
//       reclaiming the same slots, and must name nothing.
fn pinnedResetSlotsForTest() void {
    for (&pinned_slots) |*s| {
        s.state.store(pinnedState(0, PINNED_FREE), .monotonic);
        s.conn.store(null, .monotonic);
        s.lease.store(0, .monotonic);
    }
}

/// Whether a pinned release gave back exactly `conn` under exactly `lease`.
fn heldIs(held: ?Held, conn: *pg.Conn, lease: u64) bool {
    const h = held orelse return false;
    return h.conn == conn and h.lease == lease;
}

test "pinned_slots: concurrent claim/get/free is race-free (no lost slot, no double handle, no stale reach)" {
    // Reset the shared global array — earlier tests share this process.
    pinnedResetSlotsForTest();

    const Worker = struct {
        fn run(id: usize, mismatches: *std.atomic.Value(usize)) void {
            var i: usize = 0;
            while (i < 5000) : (i += 1) {
                // Unique, non-null, correctly-aligned fake pointer per (id, i).
                const tag: usize = ((id + 1) << 24) | (i + 1);
                const fake: *pg.Conn = @ptrFromInt(tag * @alignOf(pg.Conn));
                const ref = pinnedClaimSlot(fake, tag * 2 + 1) orelse continue; // full → retry
                // Round trip through the FFI encoding, as Python holds it.
                const handle = pinnedHandleOf(ref);
                const back = pinnedRefOf(handle) orelse {
                    _ = mismatches.fetchAdd(1, .monotonic);
                    continue;
                };
                // While we hold the slot (LIVE), no other thread can win it, so
                // a read MUST return our own pointer. A double-handle bug would
                // let another thread overwrite it → mismatch.
                if (pinnedLive(back) != fake) {
                    _ = mismatches.fetchAdd(1, .monotonic);
                }
                if (!heldIs(pinnedFreeSlot(back), fake, tag * 2 + 1)) {
                    _ = mismatches.fetchAdd(1, .monotonic);
                }
                // Stale: the slot may already belong to another thread.
                if (pinnedLive(back) != null) {
                    _ = mismatches.fetchAdd(1, .monotonic);
                }
                if (pinnedFreeSlot(back) != null) {
                    _ = mismatches.fetchAdd(1, .monotonic);
                }
            }
        }
    };

    var mismatches = std.atomic.Value(usize).init(0);
    var threads: [8]std.Thread = undefined;
    for (&threads, 0..) |*t, id| {
        t.* = try std.Thread.spawn(.{}, Worker.run, .{ id, &mismatches });
    }
    for (&threads) |t| t.join();

    try std.testing.expectEqual(@as(usize, 0), mismatches.load(.monotonic));
    // Every slot must be free and null again — no leaked LIVE, no orphan.
    for (&pinned_slots) |*s| {
        try std.testing.expectEqual(PINNED_FREE, s.state.load(.monotonic) & PINNED_PHASE_MASK);
        try std.testing.expect(s.conn.load(.monotonic) == null);
    }
    pinnedResetSlotsForTest();
}

test "pinned handle: a released handle never names the slot's next occupant" {
    pinnedResetSlotsForTest();
    const fake_a: *pg.Conn = @ptrFromInt(0x1000 * @alignOf(pg.Conn));
    const fake_b: *pg.Conn = @ptrFromInt(0x2000 * @alignOf(pg.Conn));
    const a = pinnedClaimSlot(fake_a, 1).?;
    const handle_a = pinnedHandleOf(a);
    try std.testing.expectEqual(fake_a, pinnedFreeSlot(pinnedRefOf(handle_a).?).?.conn);
    const b = pinnedClaimSlot(fake_b, 3).?;
    const handle_b = pinnedHandleOf(b);
    // Same slot, next generation, different handle.
    try std.testing.expectEqual(a.slot, b.slot);
    try std.testing.expectEqual(a.gen + 1, b.gen);
    try std.testing.expect(handle_a != handle_b);
    // A's handle reaches nothing and releases nothing; B is untouched.
    try std.testing.expect(pinnedLive(pinnedRefOf(handle_a).?) == null);
    try std.testing.expect(pinnedFreeSlot(pinnedRefOf(handle_a).?) == null);
    try std.testing.expectEqual(fake_b, pinnedLive(pinnedRefOf(handle_b).?).?);
    // B's release gives back B's connection under B's lease, not A's.
    const held_b = pinnedFreeSlot(pinnedRefOf(handle_b).?).?;
    try std.testing.expectEqual(fake_b, held_b.conn);
    try std.testing.expectEqual(@as(u64, 3), held_b.lease);
    // A value for a free slot at its current generation was never handed out.
    try std.testing.expect(pinnedFreeSlot(.{ .slot = b.slot, .gen = b.gen + 1 }) == null);
    try std.testing.expectEqual(PINNED_FREE, pinned_slots[b.slot].state.load(.monotonic) & PINNED_PHASE_MASK);
    pinnedResetSlotsForTest();
}

test "pinned handle: encoding round-trips, stays below -1, refuses what it cannot name, wraps the generation" {
    try std.testing.expectEqual(@as(i64, -2), pinnedHandleOf(.{ .slot = 0, .gen = 0 }));
    try std.testing.expectEqual(@as(i64, -3), pinnedHandleOf(.{ .slot = 1, .gen = 0 }));
    try std.testing.expectEqual(@as(i64, -1026), pinnedHandleOf(.{ .slot = 0, .gen = 1 }));
    const edges = [_]PinnedRef{
        .{ .slot = 0, .gen = 0 },
        .{ .slot = MAX_PINNED_SLOTS - 1, .gen = 0 },
        .{ .slot = 7, .gen = 12345 },
        .{ .slot = MAX_PINNED_SLOTS - 1, .gen = PINNED_GEN_MASK },
    };
    for (edges) |ref| {
        const h = pinnedHandleOf(ref);
        try std.testing.expect(h < -1);
        const back = pinnedRefOf(h).?;
        try std.testing.expectEqual(ref.slot, back.slot);
        try std.testing.expectEqual(ref.gen, back.gen);
    }
    // The most negative handle the encoding produces, and one past it.
    const lowest = pinnedHandleOf(.{ .slot = MAX_PINNED_SLOTS - 1, .gen = PINNED_GEN_MASK });
    try std.testing.expectEqual(-@as(i64, @intCast(PINNED_PAYLOAD_LIMIT)) - 1, lowest);
    try std.testing.expect(pinnedRefOf(lowest - 1) == null);
    try std.testing.expect(pinnedRefOf(std.math.minInt(i64)) == null);
    try std.testing.expect(pinnedRefOf(-1) == null);
    try std.testing.expect(pinnedRefOf(0) == null);
    try std.testing.expect(pinnedRefOf(std.math.maxInt(i64)) == null);
    // The generation wraps inside its mask: a release at the last generation
    // frees the slot at generation 0.
    pinnedResetSlotsForTest();
    const fake: *pg.Conn = @ptrFromInt(0x3000 * @alignOf(pg.Conn));
    pinned_slots[0].state.store(pinnedState(PINNED_GEN_MASK, PINNED_FREE), .monotonic);
    const last = pinnedClaimSlot(fake, 1).?;
    try std.testing.expectEqual(PINNED_GEN_MASK, last.gen);
    try std.testing.expectEqual(fake, pinnedFreeSlot(last).?.conn);
    try std.testing.expectEqual(pinnedState(0, PINNED_FREE), pinned_slots[0].state.load(.monotonic));
    pinnedResetSlotsForTest();
}

fn poolRegistryResetForTest() void {
    pool_registry.deinit(allocator);
    pool_registry = .empty;
}

fn threadSlotsResetForTest() void {
    for (&thread_slots) |*s| {
        s.owner_tid.store(0, .monotonic);
        s.busy.store(false, .monotonic);
        s.conn = null;
        s.lease = 0;
        s.pool_handle.store(-1, .monotonic);
    }
}

test "pool handle: encoding round-trips, the first pool at an index is the index, refuses what it cannot name" {
    try std.testing.expectEqual(@as(i64, 0), poolHandleOf(.{ .index = 0, .gen = 0 }));
    try std.testing.expectEqual(@as(i64, 7), poolHandleOf(.{ .index = 7, .gen = 0 }));
    try std.testing.expectEqual(@as(i64, 1 << POOL_INDEX_BITS), poolHandleOf(.{ .index = 0, .gen = 1 }));
    const edges = [_]PoolRef{
        .{ .index = 0, .gen = 0 },
        .{ .index = MAX_POOL_INDEX - 1, .gen = 0 },
        .{ .index = 3, .gen = 99 },
        .{ .index = MAX_POOL_INDEX - 1, .gen = POOL_GEN_MASK },
    };
    for (edges) |ref| {
        const h = poolHandleOf(ref);
        try std.testing.expect(h >= 0);
        const back = poolRefOf(h).?;
        try std.testing.expectEqual(ref.index, back.index);
        try std.testing.expectEqual(ref.gen, back.gen);
    }
    const highest = poolHandleOf(.{ .index = MAX_POOL_INDEX - 1, .gen = POOL_GEN_MASK });
    try std.testing.expectEqual(@as(i64, @intCast(POOL_HANDLE_LIMIT - 1)), highest);
    try std.testing.expect(poolRefOf(highest + 1) == null);
    try std.testing.expect(poolRefOf(std.math.maxInt(i64)) == null);
    try std.testing.expect(poolRefOf(-1) == null);
    try std.testing.expect(poolRefOf(-2) == null);
}

test "pool registry: a closed pool's handle never names the index's next pool, and a second close detaches nothing" {
    poolRegistryResetForTest();
    defer poolRegistryResetForTest();
    const fake_a: *pg.Pool = @ptrFromInt(0x1000 * @alignOf(pg.Pool));
    const fake_b: *pg.Pool = @ptrFromInt(0x2000 * @alignOf(pg.Pool));
    const handle_a = registryInsertLocked(fake_a).?;
    try std.testing.expectEqual(@as(i64, 0), handle_a);
    try std.testing.expectEqual(PoolHandleState.open, poolHandleStateLocked(handle_a));
    try std.testing.expectEqual(fake_a, registryDetachLocked(handle_a).?);
    try std.testing.expectEqual(PoolHandleState.closed, poolHandleStateLocked(handle_a));
    // The next pool takes the same index under the next generation.
    const handle_b = registryInsertLocked(fake_b).?;
    try std.testing.expect(handle_a != handle_b);
    try std.testing.expectEqual(poolRefOf(handle_a).?.index, poolRefOf(handle_b).?.index);
    // A's handle names nothing: no lookup, no detach, stated as closed.
    try std.testing.expect(registryLookupLocked(handle_a) == null);
    try std.testing.expect(registryDetachLocked(handle_a) == null);
    try std.testing.expectEqual(PoolHandleState.closed, poolHandleStateLocked(handle_a));
    try std.testing.expectEqual(fake_b, registryLookupLocked(handle_b).?);
    // A handle ahead of the entry's generation, or past the registry, was never issued.
    try std.testing.expectEqual(PoolHandleState.never_issued, poolHandleStateLocked(poolHandleOf(.{ .index = 0, .gen = 5 })));
    try std.testing.expectEqual(PoolHandleState.never_issued, poolHandleStateLocked(poolHandleOf(.{ .index = 9, .gen = 0 })));
    try std.testing.expectEqual(PoolHandleState.never_issued, poolHandleStateLocked(-1));
}

test "thread-owned slots: a closed pool's leftover slot is not counted against the pool that reuses its index" {
    threadSlotsResetForTest();
    defer threadSlotsResetForTest();
    const old_handle = poolHandleOf(.{ .index = 2, .gen = 0 });
    const new_handle = poolHandleOf(.{ .index = 2, .gen = 1 });
    // A slot left busy on the old pool by an owner that has not touched it since.
    thread_slots[0].owner_tid.store(0xA11CE, .monotonic);
    thread_slots[0].busy.store(true, .monotonic);
    thread_slots[0].pool_handle.store(old_handle, .monotonic);
    // Two slots on the new pool.
    thread_slots[1].owner_tid.store(0xB0B, .monotonic);
    thread_slots[1].pool_handle.store(new_handle, .monotonic);
    thread_slots[2].owner_tid.store(0xCAFE, .monotonic);
    thread_slots[2].pool_handle.store(new_handle, .monotonic);
    try std.testing.expectEqual(@as(usize, 1), countThreadOwnedForPool(old_handle));
    try std.testing.expectEqual(@as(usize, 2), countThreadOwnedForPool(new_handle));
    // A new pool of three with two owned has one to give: not hopeless.
    try std.testing.expect(!poolHopeless(new_handle, 3));
    try std.testing.expect(poolHopeless(new_handle, 2));
}

test "type catalog Snapshot: merge keeps entries sorted, replaces a re-registered OID, find answers each" {
    const alloc = std.testing.allocator;
    const first = try pg.types.catalog.Snapshot.merge(alloc, null, &.{
        .{ .oid = 30000, .type = .{ .class = .text } },
        .{ .oid = 20000, .type = .{ .class = .array, .elem = .text } },
    });
    defer first.destroy(alloc);
    const second = try pg.types.catalog.Snapshot.merge(alloc, first, &.{
        .{ .oid = 25000, .type = .{ .class = .other } },
        .{ .oid = 30000, .type = .{ .class = .other } },
    });
    defer second.destroy(alloc);
    // The old snapshot is untouched by the merge.
    try std.testing.expectEqual(pg.types.catalog.TypeClass.text, first.find(30000).?.class);
    try std.testing.expect(first.find(25000) == null);
    try std.testing.expectEqual(@as(usize, 3), second.entries.len);
    try std.testing.expectEqual(pg.types.catalog.TypeClass.other, second.find(30000).?.class);
    try std.testing.expectEqual(pg.types.catalog.TypeClass.text, second.find(20000).?.elem);
    try std.testing.expect(second.find(1) == null);
    try std.testing.expect(second.find(99999) == null);
}

test "type catalog columnTypeOf: enums and strings are text, an array carries its element's class" {
    try std.testing.expectEqual(pg.types.catalog.ColumnType{ .class = .text }, pg.types.catalog.columnTypeOf('e', 'E', 0, 0));
    try std.testing.expectEqual(pg.types.catalog.ColumnType{ .class = .text }, pg.types.catalog.columnTypeOf('b', 'S', 0, 0));
    try std.testing.expectEqual(pg.types.catalog.ColumnType{ .class = .other }, pg.types.catalog.columnTypeOf('b', 'U', 0, 0));
    try std.testing.expectEqual(pg.types.catalog.ColumnType{ .class = .array, .elem = .text }, pg.types.catalog.columnTypeOf('b', 'A', 'e', 'E'));
    try std.testing.expectEqual(pg.types.catalog.ColumnType{ .class = .array, .elem = .other }, pg.types.catalog.columnTypeOf('b', 'A', 'b', 'Z'));
    // An element the catalogue calls an array is not followed.
    try std.testing.expectEqual(pg.types.catalog.ColumnType{ .class = .array, .elem = .other }, pg.types.catalog.columnTypeOf('b', 'A', 'b', 'A'));
}

test "redactEchoedSecrets: a missed-slash DSN's credential, echoed as a database name" {
    const a = std.testing.allocator;
    const said = redactEchoedSecrets(
        a,
        "database \"svcuser:Sup3rS3cret@db.internal/prod_db\" does not exist",
        "postgresql:/svcuser:Sup3rS3cret@db.internal/prod_db",
        null,
        .{},
    );
    defer said.deinit(a);
    try std.testing.expectEqualStrings(
        "database \"svcuser:<redacted>@db.internal/prod_db\" does not exist",
        said.text,
    );
}

test "redactEchoedSecrets: a percent-encoded password is withheld as it was sent" {
    const a = std.testing.allocator;
    const said = redactEchoedSecrets(a, "role \"p@ss\" said p@ss", "postgres://u:p%40ss@h/db", null, .{});
    defer said.deinit(a);
    try std.testing.expect(std.mem.find(u8, said.text, "p@ss") == null);
}

test "redactEchoedSecrets: a quoted conninfo password, and the one authenticated with" {
    const a = std.testing.allocator;
    const said = redactEchoedSecrets(a, "x s3cret y hunter2 z", "host=h password='s3cret' dbname=d", "hunter2", .{});
    defer said.deinit(a);
    try std.testing.expectEqualStrings("x <redacted> y <redacted> z", said.text);
}

test "redactEchoedSecrets: a message with nothing to withhold is handed back as it came" {
    const a = std.testing.allocator;
    const text = "database \"orders\" does not exist";
    const said = redactEchoedSecrets(a, text, "postgres://u:pw@h/orders", "pw2", .{});
    defer said.deinit(a);
    try std.testing.expect(said.text.ptr == text.ptr);
}

test "redactEchoedSecrets: a user name typed as name:password is withheld where the server echoes it" {
    const a = std.testing.allocator;
    // In the query, percent-encoded, and in the userinfo with its colon escaped.
    for ([_][]const u8{
        "postgresql://h:5432/db?user=svc:Tok3nA",
        "postgresql://h:5432/db?user=svc%3ATok3nA",
        "postgresql://svc%3ATok3nA@h:5432/db",
    }) |dsn| {
        const said = redactEchoedSecrets(a, "role \"svc:Tok3nA\" does not exist", dsn, null, .{});
        defer said.deinit(a);
        try std.testing.expectEqualStrings("role \"svc:<redacted>\" does not exist", said.text);
    }
    // A caller that holds only the names it sent (the pool's reconnect path).
    const said = redactEchoedSecrets(a, "password authentication failed for user \"svc:Tok3nA\"", "", null, .{ .user = "svc:Tok3nA" });
    defer said.deinit(a);
    try std.testing.expectEqualStrings("password authentication failed for user \"svc:<redacted>\"", said.text);
}

test "redactEchoedSecrets: userinfo written into the database name is withheld" {
    const a = std.testing.allocator;
    const text = "database \"svc:Tok3nB@db.internal/orders\" does not exist";
    const want = "database \"svc:<redacted>@db.internal/orders\" does not exist";
    const from_dsn = redactEchoedSecrets(a, text, "postgresql://h:5432/svc:Tok3nB@db.internal/orders", null, .{});
    defer from_dsn.deinit(a);
    try std.testing.expectEqualStrings(want, from_dsn.text);
    const from_sent = redactEchoedSecrets(a, text, "", null, .{ .database = "svc:Tok3nB@db.internal/orders" });
    defer from_sent.deinit(a);
    try std.testing.expectEqualStrings(want, from_sent.text);
}

test "redactDsn: the credential a user name or a database name carries is withheld" {
    const a = std.testing.allocator;
    const cases = [_]struct { in: []const u8, want: []const u8 }{
        .{ .in = "postgresql://h/db?user=svc:Tok3n&sslmode=disable", .want = "postgresql://h/db?user=svc:<redacted>&sslmode=disable" },
        .{ .in = "postgresql://h/db?user=svc%3ATok3n", .want = "postgresql://h/db?user=svc%3A<redacted>" },
        .{ .in = "host=h user='svc:Tok 3n' dbname=d", .want = "host=h user='svc:<redacted>' dbname=d" },
        .{ .in = "postgresql://svc%3ATok3n@h/db", .want = "postgresql://svc%3A<redacted>@h/db" },
        .{ .in = "postgresql://svc%3ATok3n:pw@h/db", .want = "postgresql://svc%3A<redacted>:<redacted>@h/db" },
        .{ .in = "postgresql://h:5432/svc:Tok3n@h2/db", .want = "postgresql://h:5432/svc:<redacted>@h2/db" },
        // A default user filled in ahead of it does not hide the database name's.
        .{ .in = "postgresql://app@h:5432/svc:Tok3n@h2/db", .want = "postgresql://app@h:5432/svc:<redacted>@h2/db" },
        .{ .in = "postgresql://a%3Ab@h/svc:c@h2/db", .want = "postgresql://a%3A<redacted>@h/svc:<redacted>@h2/db" },
        // A plain user name, and a database name with no userinfo in it, survive.
        .{ .in = "postgresql://h/db?user=app", .want = "postgresql://h/db?user=app" },
        .{ .in = "postgresql://u@h/a:b", .want = "postgresql://u@h/a:b" },
    };
    for (cases) |case| {
        const safe = redactDsn(a, case.in);
        defer safe.deinit(a);
        try std.testing.expectEqualStrings(case.want, safe.text);
    }
}

test "redactDsn: a libpq keyword connection string is redacted too" {
    const a = std.testing.allocator;
    const safe = redactDsn(a, "host=db.internal port=5432 user=app password=Sup3rS3cret dbname=orders");
    defer safe.deinit(a);
    try std.testing.expect(std.mem.find(u8, safe.text, "Sup3rS3cret") == null);
    try std.testing.expectEqualStrings(
        "host=db.internal port=5432 user=app password=<redacted> dbname=orders",
        safe.text,
    );
}

test "redactDsn: the keyword's value may be quoted, spaced, empty or last" {
    const a = std.testing.allocator;
    const cases = [_]struct { in: []const u8, want: []const u8 }{
        // Single quotes, which is how libpq carries a value with a blank in it.
        .{ .in = "host=db password='se cret' dbname=x", .want = "host=db password=<redacted> dbname=x" },
        // A quote escaped inside the quoted value.
        .{ .in = "host=db password='a\\'b' dbname=x", .want = "host=db password=<redacted> dbname=x" },
        // An unterminated quote takes the rest of the string with it.
        .{ .in = "host=db password='abc", .want = "host=db password=<redacted>" },
        // Blanks around the `=`, which libpq allows.
        .{ .in = "host=db password = secret dbname=x", .want = "host=db password = <redacted> dbname=x" },
        // Two literal quote characters are an ordinary two-byte value.
        .{ .in = "host=db password=\"\" dbname=x", .want = "host=db password=<redacted> dbname=x" },
        // An empty value at the very end.
        .{ .in = "host=db password=", .want = "host=db password=<redacted>" },
        // The keyword first, and the second secret keyword as well.
        .{ .in = "password=a sslpassword=b host=db", .want = "password=<redacted> sslpassword=<redacted> host=db" },
        // Case is not what makes it a keyword.
        .{ .in = "host=db PASSWORD=Sup3r", .want = "host=db PASSWORD=<redacted>" },
        // Runs of blanks, and a tab.
        .{ .in = "host=db\tpassword=x  dbname=y", .want = "host=db\tpassword=<redacted>  dbname=y" },
        // A backslash escapes the blank that would otherwise end the value.
        .{ .in = "host=db password=a\\ b dbname=x", .want = "host=db password=<redacted> dbname=x" },
        // A word merely ENDING in the keyword is not the keyword.
        .{ .in = "host=db reset_password=1", .want = "host=db reset_password=1" },
        // Nothing to find.
        .{ .in = "host=db user=app dbname=orders", .want = "host=db user=app dbname=orders" },
    };
    for (cases) |case| {
        const safe = redactDsn(a, case.in);
        defer safe.deinit(a);
        try std.testing.expectEqualStrings(case.want, safe.text);
    }
}

test "redactDsn: a URL that carries the password as a query parameter" {
    const a = std.testing.allocator;
    // libpq reads a URI's query parameters as connection keywords, so this IS
    // the password — and `&` ends it, so the parameters after it survive.
    {
        const safe = redactDsn(a, "postgresql://app@db.internal:5432/orders?password=Sup3rS3cret&application_name=api");
        defer safe.deinit(a);
        try std.testing.expectEqualStrings(
            "postgresql://app@db.internal:5432/orders?password=<redacted>&application_name=api",
            safe.text,
        );
    }
    // Both halves of the rule on one string: userinfo AND query.
    {
        const safe = redactDsn(a, "postgresql://app:inline@db.internal/orders?sslpassword=keypw");
        defer safe.deinit(a);
        try std.testing.expectEqualStrings(
            "postgresql://app:<redacted>@db.internal/orders?sslpassword=<redacted>",
            safe.text,
        );
    }
    // A query value with an `&` in it: the parameter ends at the `&`, which is
    // the URL's grammar, and what follows is a separate parameter.
    {
        const safe = redactDsn(a, "postgresql://db/orders?password=a&b=2");
        defer safe.deinit(a);
        try std.testing.expectEqualStrings("postgresql://db/orders?password=<redacted>&b=2", safe.text);
    }
}

test "redactDsn: a password whose value is itself the word password" {
    const a = std.testing.allocator;
    // The scan must not treat the masked value's own bytes as a second
    // parameter, and must not stop at the first one either.
    const safe = redactDsn(a, "host=db password=password=x dbname=y password=z");
    defer safe.deinit(a);
    try std.testing.expectEqualStrings("host=db password=<redacted> dbname=y password=<redacted>", safe.text);
}

test "redactDsn: the password is withheld and everything an operator acts on survives" {
    const a = std.testing.allocator;
    const safe = redactDsn(a, "postgresql://svcuser:Sup3rS3cret@db.internal:5432/prod");
    defer safe.deinit(a);
    try std.testing.expectEqualStrings(
        "postgresql://svcuser:<redacted>@db.internal:5432/prod",
        safe.text,
    );
    try std.testing.expect(std.mem.find(u8, safe.text, "Sup3rS3cret") == null);
}

test "redactDsn: a DSN with no password is handed back as it came" {
    const a = std.testing.allocator;
    for ([_][]const u8{
        "postgresql://svcuser@db.internal:5432/prod",
        "postgresql://db.internal:5432/prod",
        "host=db.internal dbname=prod",
        "",
    }) |dsn| {
        const safe = redactDsn(a, dsn);
        defer safe.deinit(a);
        try std.testing.expectEqualStrings(dsn, safe.text);
        try std.testing.expect(safe.owned == null);
    }
}

test "redactDsn: a DSN that will not parse is still redacted, and split at the last @" {
    // This is the shape the URL parser refuses (a port that is not a
    // number), and it still has a credential in it. A password containing
    // an @ is split the way urlsplit splits it — at the LAST one.
    const a = std.testing.allocator;
    const safe = redactDsn(a, "postgresql://svcuser:p@ss w0rd@db.internal:notaport/prod");
    defer safe.deinit(a);
    try std.testing.expectEqualStrings(
        "postgresql://svcuser:<redacted>@db.internal:notaport/prod",
        safe.text,
    );
    try std.testing.expect(std.mem.find(u8, safe.text, "ss w0rd") == null);
}

test "redactDsn: a password that also appears in the path is not substituted there" {
    const a = std.testing.allocator;
    const safe = redactDsn(a, "postgresql://u:prod@db.internal/prod?application_name=prod");
    defer safe.deinit(a);
    try std.testing.expectEqualStrings(
        "postgresql://u:<redacted>@db.internal/prod?application_name=prod",
        safe.text,
    );
}

test "redactDsn: a credential in a URL that never opened an authority is withheld too" {
    // `postgres:/user:pass@host/db` — one slash instead of two. The URL parser
    // finds no "//" and refuses it as not a URL, with the password still in it.
    const a = std.testing.allocator;
    const safe = redactDsn(a, "postgresql:/svcuser:Sup3rS3cret@db.internal/prod");
    defer safe.deinit(a);
    try std.testing.expectEqualStrings(
        "postgresql:/svcuser:<redacted>@db.internal/prod",
        safe.text,
    );
}

test "redactDsn: a well-formed URL's path and query are never searched for one" {
    // The widening above must not reach a URL that HAS an authority: an @ in
    // the query is not a credential, and mangling it would lose information the
    // message exists to carry.
    const a = std.testing.allocator;
    const safe = redactDsn(a, "postgresql://db.internal/prod?application_name=a:b@c");
    defer safe.deinit(a);
    try std.testing.expectEqualStrings(
        "postgresql://db.internal/prod?application_name=a:b@c",
        safe.text,
    );
    try std.testing.expect(safe.owned == null);
}

// ── Key caches a reader renders from after the lock ─────────────────────────

/// The column names every key-cache test renders; the fragment for the first
/// column is what a reader checks is still intact.
const epoch_test_names = [_][]const u8{ "alpha", "beta" };

/// Look `hash`'s JSON key entry up the way `_db_query_json` does and hand back
/// its first fragment — a slice into the cache's own memory.
fn epochTestLookup(hash: u64) []const u8 {
    var names = epoch_test_names;
    column_cache_mutex.lockDetaching();
    defer column_cache_mutex.unlock();
    const entry = getOrCreateJsonKeys(hash, &names).?;
    return entry.fragments[0];
}

/// Fill the JSON key cache until it evicts everything, from another thread,
/// the way unrelated statements do.
fn epochTestChurn(base: u64) void {
    var names = [_][]const u8{"churn"};
    for (0..COLUMN_CACHE_MAX + 1) |i| {
        column_cache_mutex.lockDetaching();
        _ = getOrCreateJsonKeys(base + i, &names);
        column_cache_mutex.unlock();
    }
}

test "a JSON key entry another thread evicts stays readable until the reader's window closes" {
    // Run with -Dheap-safety=true: the SafeAllocator overwrites a freed block,
    // so a fragment freed under the reader reads as garbage below. Without the
    // retirement the entry was freed by the churn and the checks fail.
    const hash: u64 = 0x5afe_0001;
    const w = ColumnKeyEpoch.slot();
    ColumnKeyEpoch.enter(w);
    const fragment = epochTestLookup(hash);
    try std.testing.expectEqualStrings("{\"alpha\":", fragment);
    const before = ColumnKeyEpoch.pendingRetired();

    const t = try std.Thread.spawn(.{}, epochTestChurn, .{@as(u64, 0x5afe_1000_0000)});
    t.join();

    // The cache was emptied from under this reader: the entry was retired, not
    // freed, and the bytes it renders from are still its own.
    try std.testing.expectEqualStrings("{\"alpha\":", fragment);
    try std.testing.expect(ColumnKeyEpoch.pendingRetired() > before);

    ColumnKeyEpoch.leave(w);
    // Once every window that could hold it has closed, the next eviction frees
    // it — nothing accumulates.
    column_cache_mutex.lockDetaching();
    retireColumnKeys(&.{}, &.{});
    column_cache_mutex.unlock();
    try std.testing.expectEqual(@as(usize, 0), ColumnKeyEpoch.pendingRetired());
}

test "an entry dropped after a cached-plan error stays readable until the reader's window closes" {
    const hash: u64 = 0x5afe_0002;
    const w = ColumnKeyEpoch.slot();
    ColumnKeyEpoch.enter(w);
    const fragment = epochTestLookup(hash);
    invalidateColumnCaches(hash);
    try std.testing.expectEqualStrings("{\"alpha\":", fragment);
    try std.testing.expect(ColumnKeyEpoch.pendingRetired() > 0);
    ColumnKeyEpoch.leave(w);
    column_cache_mutex.lockDetaching();
    retireColumnKeys(&.{}, &.{});
    column_cache_mutex.unlock();
    try std.testing.expectEqual(@as(usize, 0), ColumnKeyEpoch.pendingRetired());
}

test "a prepared-statement name is the caller's copy, whatever the cache does next" {
    var buf: PrepNameBuf = undefined;
    const name = getPreparedName("SELECT 'prep-name-copy'", &buf);
    try std.testing.expect(std.mem.startsWith(u8, name, "hd_"));
    try std.testing.expect(@intFromPtr(name.ptr) == @intFromPtr(&buf));
    // A name longer than the buffer is refused, never cut short.
    var small: PrepNameBuf = undefined;
    try std.testing.expectEqualStrings("", copyPrepName("hd_123456789012345678901", &small));
}

test "a prepared-statement name is never minted twice, past the 32-bit boundary" {
    // A connection caches statements by name alone, so a counter that wrapped
    // back to hd_0 would run whatever statement hd_0 named first.
    prep_stmt_counter.store(std.math.maxInt(u32), .monotonic);
    var a_buf: PrepNameBuf = undefined;
    var b_buf: PrepNameBuf = undefined;
    const a = getPreparedName("SELECT 'prep-name-u32-last'", &a_buf);
    const b = getPreparedName("SELECT 'prep-name-u32-past'", &b_buf);
    try std.testing.expectEqualStrings("hd_4294967295", a);
    try std.testing.expectEqualStrings("hd_4294967296", b);
    // The widest name the counter can ever spell still fits the copy buffer.
    prep_stmt_counter.store(std.math.maxInt(u64), .monotonic);
    var c_buf: PrepNameBuf = undefined;
    try std.testing.expectEqualStrings("hd_18446744073709551615", getPreparedName("SELECT 'prep-name-u64-last'", &c_buf));
}

// ── TIMETZ fields ───────────────────────────────────────────────────────────

test "timetz: an hour outside the day is refused before anything is narrowed" {
    // Every one of these is wire data no server sends. The hour of
    // maxInt(i64) microseconds is about 2.5e9, which does not fit a c_int:
    // narrowing it before the range test panicked in a safe build.
    try std.testing.expect(timetzFields(std.math.maxInt(i64), 0) == null);
    try std.testing.expect(timetzFields(std.math.minInt(i64), 0) == null);
    try std.testing.expect(timetzFields(86_400_000_000, 0) == null); // 24:00:00
    try std.testing.expect(timetzFields(-3_600_000_001, 0) == null);
    // An offset of minInt(i32) negates in i64.
    const f = timetzFields(3_723_000_004, std.math.minInt(i32)).?;
    try std.testing.expectEqual(@as(c_int, 1), f.hour);
    try std.testing.expectEqual(@as(c_int, 2), f.minute);
    try std.testing.expectEqual(@as(c_int, 3), f.second);
    try std.testing.expectEqual(@as(c_int, 4), f.micro);
    try std.testing.expectEqual(@as(i64, 2147483648), f.east_secs);
}

// ── hstore / tsvector / tsquery readers ─────────────────────────────────────

test "tsquery: a left-deep tree far deeper than any stack is rendered in order" {
    const alloc = std.testing.allocator;
    // 'a' & 'a' & ... with DEPTH operators: DEPTH OPER nodes then DEPTH+1 VALs,
    // in prefix order — the shape to_tsquery produces for a long AND chain.
    const DEPTH = 50_000;
    var payload: std.ArrayList(u8) = .empty;
    defer payload.deinit(alloc);
    var hdr: [4]u8 = undefined;
    std.mem.writeInt(i32, &hdr, 2 * DEPTH + 1, .big);
    try payload.appendSlice(alloc, &hdr);
    for (0..DEPTH) |_| try payload.appendSlice(alloc, &.{ 2, 2 });
    for (0..DEPTH + 1) |_| try payload.appendSlice(alloc, &.{ 1, 0, 0, 'a', 0 });
    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(alloc);
    try pg.types.tsearch.renderTsquery(alloc, payload.items, .utf8, pg.types.tsearch.ListSink{ .alloc = alloc, .list = &out });
    try std.testing.expectEqual((DEPTH + 1) * 3 + DEPTH * 3, out.items.len);
    try std.testing.expect(std.mem.startsWith(u8, out.items, "'a' & 'a' & "));
}

test "tsquery: an operator's right operand comes first on the wire and last in the text" {
    const alloc = std.testing.allocator;
    // OR, then its right operand NOT(x:*), then its left operand y:
    // the server's `'y' | !'x':*`.
    const payload = [_]u8{ 0, 0, 0, 4, 2, 3, 2, 1, 1, 0, 1, 'x', 0, 1, 0, 0, 'y', 0 };
    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(alloc);
    try pg.types.tsearch.renderTsquery(alloc, &payload, .utf8, pg.types.tsearch.ListSink{ .alloc = alloc, .list = &out });
    try std.testing.expectEqualStrings("'y' | !'x':*", out.items);
}

test "tsquery: a payload that ends inside the tree is malformed, not a shorter query" {
    const alloc = std.testing.allocator;
    // AND declared with two operands, only one present.
    const payload = [_]u8{ 0, 0, 0, 3, 2, 2, 1, 0, 0, 'a', 0 };
    var out: std.ArrayList(u8) = .empty;
    defer out.deinit(alloc);
    try std.testing.expectError(error.Malformed, pg.types.tsearch.renderTsquery(alloc, &payload, .utf8, pg.types.tsearch.ListSink{ .alloc = alloc, .list = &out }));
}

test "tsquery: a quote or backslash byte inside a client-only encoding's character is not doubled" {
    const alloc = std.testing.allocator;
    const Case = struct { enc: pg.types.ClientEncoding, lexeme: []const u8, text: []const u8 };
    // bounded: the cases below, written out at compile time.
    const cases = [_]Case{
        // SJIS: half-width katakana 0xC2 is one byte; 0x95 0x5C is one kanji.
        .{ .enc = .sjis, .lexeme = "\xc2\x95\x5c", .text = "'\xc2\x95\x5c'" },
        // The same bytes read as UTF8 bytes: the 0x5C is a backslash.
        .{ .enc = .utf8, .lexeme = "\xc2\x95\x5c", .text = "'\xc2\x95\x5c\x5c'" },
        // BIG5 and GBK: every high byte leads a pair.
        .{ .enc = .big5, .lexeme = "\xb3\x5c\x5c", .text = "'\xb3\x5c\x5c\x5c'" },
        .{ .enc = .gbk, .lexeme = "\xe2\x82\xac\x5c", .text = "'\xe2\x82\xac\x5c'" },
        // GB18030: a second byte of 0x30-0x39 makes four; otherwise two.
        .{ .enc = .gb18030, .lexeme = "\x81\x30\x81\x30\x81\x5c", .text = "'\x81\x30\x81\x30\x81\x5c'" },
        // JOHAB: a quote byte can be the second byte of a pair.
        .{ .enc = .johab, .lexeme = "\x88\x27", .text = "'\x88\x27'" },
        // UHC: a pair, then a real quote, doubled.
        .{ .enc = .uhc, .lexeme = "\xb0\xa1'", .text = "'\xb0\xa1'''" },
        // A character cut off at the lexeme's end is taken as far as it goes.
        .{ .enc = .sjis, .lexeme = "a\\\x95", .text = "'a\\\\\x95'" },
    };
    for (cases) |case| {
        var payload: std.ArrayList(u8) = .empty;
        defer payload.deinit(alloc);
        try payload.appendSlice(alloc, &.{ 0, 0, 0, 1, 1, 0, 0 });
        try payload.appendSlice(alloc, case.lexeme);
        try payload.append(alloc, 0);
        var out: std.ArrayList(u8) = .empty;
        defer out.deinit(alloc);
        try pg.types.tsearch.renderTsquery(alloc, payload.items, case.enc, pg.types.tsearch.ListSink{ .alloc = alloc, .list = &out });
        try std.testing.expectEqualSlices(u8, case.text, out.items);
    }
    // The canonical names the server reports.
    try std.testing.expectEqual(pg.types.ClientEncoding.sjis, pg.types.ClientEncoding.fromParameterValue("SJIS\x00"));
    try std.testing.expectEqual(pg.types.ClientEncoding.utf8, pg.types.ClientEncoding.fromParameterValue("UTF8\x00"));
    try std.testing.expectEqual(pg.types.ClientEncoding.ascii_safe, pg.types.ClientEncoding.fromParameterValue("LATIN1\x00"));
}

test "hstore: a NULL value, a stop and a value past the payload" {
    // {"k": NULL}
    var it = pg.types.tsearch.HstoreIter.init(&.{ 0, 0, 0, 1, 0, 0, 0, 1, 'k', 0xff, 0xff, 0xff, 0xff });
    const p = (try it.next()).?;
    try std.testing.expectEqualStrings("k", p.key);
    try std.testing.expect(p.value == null);
    try std.testing.expect((try it.next()) == null);
    // A value length the payload cannot hold is malformed.
    var bad = pg.types.tsearch.HstoreIter.init(&.{ 0, 0, 0, 1, 0, 0, 0, 1, 'k', 0, 0, 0, 9, 'v' });
    try std.testing.expectError(error.Malformed, bad.next());
    // So is a payload cut off before the second pair's value length: the pair
    // before it is not the whole value.
    var cut = pg.types.tsearch.HstoreIter.init(&.{ 0, 0, 0, 2, 0, 0, 0, 1, 'a', 0, 0, 0, 8, 'b', 'b', 'b', 'b', 'b', 'b', 'b', 'b', 0, 0, 0, 1, 'c' });
    _ = (try cut.next()).?;
    try std.testing.expectError(error.Malformed, cut.next());
}

test "hstore and tsvector: bytes after the last declared element are malformed" {
    // One pair {"k": "v"}, then a stray byte: the pair is not the whole value.
    var h = pg.types.tsearch.HstoreIter.init(&.{ 0, 0, 0, 1, 0, 0, 0, 1, 'k', 0, 0, 0, 1, 'v', 'x' });
    _ = (try h.next()).?;
    try std.testing.expectError(error.Malformed, h.next());
    // An empty hstore with a trailing byte.
    var he = pg.types.tsearch.HstoreIter.init(&.{ 0, 0, 0, 0, 0 });
    try std.testing.expectError(error.Malformed, he.next());
    // One lexeme "a" at position 3, then a stray byte.
    var t = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 1, 'a', 0, 0, 1, 0x40, 0x03, 0 });
    _ = (try t.next()).?;
    try std.testing.expectError(error.Malformed, t.next());
    // An empty tsvector with trailing bytes.
    var te = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 0, 'a', 0, 0 });
    try std.testing.expectError(error.Malformed, te.next());
}

test "tsvector: a payload cut short anywhere is malformed, never a shorter value" {
    // An unterminated lexeme.
    var bad = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 1, 'a', 'b', 'c' });
    try std.testing.expectError(error.Malformed, bad.next());
    // A position count past what the payload holds: nine declared, one sent.
    var short = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 1, 'a', 0, 0, 9, 0x40, 0x03 });
    try std.testing.expectError(error.Malformed, short.next());
    // A lexeme count the payload cannot hold: two declared, room for one. It
    // used to read as the empty tsvector.
    var cut = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 2, 'a', 0, 0, 0 });
    try std.testing.expectError(error.Malformed, cut.next());
    // A negative lexeme count, and a payload shorter than its header.
    var negative = pg.types.tsearch.TsvectorIter.init(&.{ 0xff, 0xff, 0xff, 0xff, 'a', 0, 0, 0 });
    try std.testing.expectError(error.Malformed, negative.next());
    var headless = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0 });
    try std.testing.expectError(error.Malformed, headless.next());
    // The empty tsvector is its header alone, and a whole value reads whole.
    var empty = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 0 });
    try std.testing.expect((try empty.next()) == null);
    var it = pg.types.tsearch.TsvectorIter.init(&.{ 0, 0, 0, 1, 'a', 0, 0, 1, 0x40, 0x03 });
    const lx = (try it.next()).?;
    try std.testing.expectEqualStrings("a", lx.lexeme);
    try std.testing.expectEqual(@as(usize, 1), lx.positionCount());
    try std.testing.expectEqual(@as(u16, 3), lx.position(0));
    try std.testing.expect((try it.next()) == null);
}

test "cidrDefect: one past the family's width and any host bit are refused" {
    const zero4: [4]u8 = @splat(0);
    const zero16: [16]u8 = @splat(0);
    // Every prefix the family admits, on an all-zero address, is a network.
    var p: usize = 0;
    while (p <= IPV4_BITS) : (p += 1) try std.testing.expect(cidrDefect(&zero4, p, IPV4_BITS) == null);
    p = 0;
    while (p <= IPV6_BITS) : (p += 1) try std.testing.expect(cidrDefect(&zero16, p, IPV6_BITS) == null);
    // One over, and the widest a u8 on the wire can say.
    try std.testing.expectEqual(CidrDefect.prefix_too_long, cidrDefect(&zero4, IPV4_BITS + 1, IPV4_BITS).?);
    try std.testing.expectEqual(CidrDefect.prefix_too_long, cidrDefect(&zero16, IPV6_BITS + 1, IPV6_BITS).?);
    try std.testing.expectEqual(CidrDefect.prefix_too_long, cidrDefect(&zero16, 255, IPV6_BITS).?);
    // The last network bit set is fine; the first host bit set is refused.
    try std.testing.expect(cidrDefect(&[_]u8{ 192, 168, 1, 0 }, 24, IPV4_BITS) == null);
    try std.testing.expect(cidrDefect(&[_]u8{ 10, 0, 0, 1 }, 32, IPV4_BITS) == null);
    try std.testing.expectEqual(CidrDefect.host_bits_set, cidrDefect(&[_]u8{ 192, 168, 1, 1 }, 24, IPV4_BITS).?);
    try std.testing.expectEqual(CidrDefect.host_bits_set, cidrDefect(&[_]u8{ 10, 128, 0, 0 }, 8, IPV4_BITS).?);
    try std.testing.expect(cidrDefect(&[_]u8{ 10, 128, 0, 0 }, 9, IPV4_BITS) == null);
    try std.testing.expectEqual(CidrDefect.host_bits_set, cidrDefect(&[_]u8{ 0, 0, 0, 1 }, 0, IPV4_BITS).?);
}

test "prefixMaskByte: the netmask bytes of every prefix" {
    try std.testing.expectEqual(@as(u8, 0), prefixMaskByte(0, 0));
    try std.testing.expectEqual(@as(u8, 0x80), prefixMaskByte(1, 0));
    try std.testing.expectEqual(@as(u8, 0xFE), prefixMaskByte(7, 0));
    try std.testing.expectEqual(@as(u8, 0xFF), prefixMaskByte(8, 0));
    try std.testing.expectEqual(@as(u8, 0), prefixMaskByte(8, 1));
    try std.testing.expectEqual(@as(u8, 0xF0), prefixMaskByte(28, 3));
    try std.testing.expectEqual(@as(u8, 0xFF), prefixMaskByte(128, 15));
}

test "timetzZoneSlot: every whole minute in ±15:59 has a slot, nothing else does" {
    try std.testing.expectEqual(@as(usize, 0), timetzZoneSlot(-TIMETZ_MAX_OFFSET_MINUTES * 60).?);
    try std.testing.expectEqual(TIMETZ_ZONE_SLOTS - 1, timetzZoneSlot(TIMETZ_MAX_OFFSET_MINUTES * 60).?);
    try std.testing.expectEqual(@as(usize, TIMETZ_MAX_OFFSET_MINUTES), timetzZoneSlot(0).?);
    // One minute past either end of PostgreSQL's range.
    try std.testing.expect(timetzZoneSlot((TIMETZ_MAX_OFFSET_MINUTES + 1) * 60) == null);
    try std.testing.expect(timetzZoneSlot(-(TIMETZ_MAX_OFFSET_MINUTES + 1) * 60) == null);
    // A seconds part, including PostgreSQL's widest ±15:59:59.
    try std.testing.expect(timetzZoneSlot(15 * 3600 + 59 * 60 + 59) == null);
    try std.testing.expect(timetzZoneSlot(-1) == null);
    // The widest i32 a payload can carry, negated, is refused rather than indexed.
    try std.testing.expect(timetzZoneSlot(-@as(i64, std.math.minInt(i32))) == null);
    try std.testing.expect(timetzZoneSlot(-@as(i64, std.math.maxInt(i32))) == null);
}
