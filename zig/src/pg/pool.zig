const std = @import("std");
const lib = @import("lib.zig");

const log = lib.log;
const Conn = lib.Conn;
const Result = lib.Result;
const TlsSource = lib.tls.Source;
const QueryRow = lib.QueryRow;
const QueryRowUnsafe = lib.QueryRowUnsafe;
const Listener = @import("listener.zig").Listener;

const pg_compat = @import("pg.zig");
const Allocator = std.mem.Allocator;
const Catalog = lib.types.catalog;

// Connections opened before `Pool.init` returns when the caller names no
// preference. Two rather than one so a second thread arriving immediately
// after startup does not pay a handshake, and so a single connection that dies
// between init and first use is not the whole pool. Everything above this is
// opened on demand (see `Opts.connect_on_init_count`).
const DEFAULT_CONNECT_ON_INIT: u16 = 2;

/// One thread waiting in `Pool.acquireUnless`, living on that thread's stack
/// for exactly as long as the wait.
///
/// The pool keeps its waiters in a queue, oldest first, and a connection (or
/// an empty slot to connect into) that comes back while anyone waits is not
/// put where any thread could take it: it is written into the oldest waiter's
/// `grant` and that waiter alone is woken. With one shared condition a thread
/// that released a connection and went straight back to `acquire` took the
/// lock before the waiter it had signalled and took the connection back, so a
/// waiter could sit out its whole timeout on a pool that was busy serving
/// everyone else the entire time. A hand-off makes a waiter's wait what the
/// queue ahead of it costs, not what the scheduler happens to decide.
///
/// Every field is read and written with the pool's `_mutex` held. A grant is
/// written and the condition signalled under that lock, and the waiter leaves
/// the queue under it, so nobody signals a waiter that has returned (its
/// stack, and the condition on it, are gone by then).
const AcquireWaiter = struct {
    cond: pg_compat.Condition = .{},
    prev: ?*AcquireWaiter = null,
    next: ?*AcquireWaiter = null,
    grant: Grant = .none,

    const Grant = union(enum) {
        /// Still waiting.
        none,
        /// A connection handed over under a lease of the waiter's own (see
        /// `Conn._lease`): no longer resident and carrying the checkout's
        /// pool reference, taken by the giver.
        conn: *Conn,
        /// An empty slot claimed on this waiter's behalf; it connects into it.
        slot,
    };
};

pub const Pool = struct {
    _opts: Opts,
    _timeout: u64,
    _conns: []*Conn,
    _available: usize,
    _missing: usize,
    _allocator: Allocator,
    _mutex: pg_compat.Mutex,
    // The waiters, oldest at the head (see `AcquireWaiter`). Non-empty only while
    // the free-list is empty and no slot is missing: whatever comes back
    // while anyone waits goes to the head of this queue instead.
    _queue_head: ?*AcquireWaiter = null,
    _queue_tail: ?*AcquireWaiter = null,
    // The TLS context every connection of this pool shares, built by the
    // first one that negotiates TLS (`tls.Source`); freed by `deinit`.
    _tls: TlsSource,
    _reconnector: Reconnector,
    _arena: std.heap.ArenaAllocator,
    // Lifetime reference count. Starts at 1 for the pool's owner (the handle
    // registry, or the direct creator in embedded use). Every successful
    // acquire() adds one reference that the matching release() drops, and any
    // code that resolves a shared *Pool from a registry must retain() under
    // that registry's lock before dereferencing. deinit() runs when the LAST
    // reference drops — so closing a pool while other threads still hold
    // checked-out connections or are blocked inside acquire() defers the
    // teardown instead of freeing memory under them (use-after-free SIGSEGV).
    _refs: std.atomic.Value(usize) = .init(1),
    // Set once when the owner starts closing the pool. Threads holding an
    // idle checked-out connection (thread-owned slots) poll this on their
    // next use and release the connection themselves — their checkout
    // reference guarantees this memory is still valid to read.
    _closing: std.atomic.Value(bool) = .init(false),
    // Contention instrumentation (task #193). All reads/writes happen
    // under _mutex, so no atomics are needed. These are cumulative
    // counters reset only on pool init; callers compute deltas.
    _waiters: usize = 0, // number of threads currently blocked in acquire's timedWait
    _max_waiters: usize = 0, // peak _waiters observed since init
    _wait_count: u64 = 0, // cumulative acquires that had to wait at least once
    _wait_total_ns: u64 = 0, // cumulative nanoseconds spent waiting
    _wait_max_ns: u64 = 0, // single longest wait observed
    _acquire_count: u64 = 0, // total successful acquires
    _timeout_count: u64 = 0, // acquires that returned error.Timeout
    _closed_count: u64 = 0, // acquires that returned error.PoolClosed
    // Releases refused with error.StaleLease (a duplicate release, or a stale
    // holder's release after a hand-off). Counted outside `_mutex`: the
    // refusal takes no lock.
    _stale_release_count: std.atomic.Value(u64) = .init(0),
    // What the newest connection this pool opened reached, under _mutex:
    // which host of the target (an index into `_opts.connect.hosts`), and
    // how it is carried (TLS and its protocol version, GSS encryption).
    _last: LastConnect = .{},

    // The extension type OIDs this pool's database assigned (see
    // `types.ExtensionOids`). Written by registration, read once per query
    // when a result is created — on their own line, so the counters above
    // that every acquire writes never invalidate it.
    _ext_vector_oid: std.atomic.Value(i32) align(std.atomic.cache_line) = .init(0),
    _ext_hstore_oid: std.atomic.Value(i32) = .init(0),
    // The types this pool's database has named (see `types.catalog`): an
    // immutable snapshot, replaced whole under `_catalog_mutex` and read with
    // one load when a statement resolves its columns. On the line above,
    // which every query already reads and no acquire writes.
    _catalog: std.atomic.Value(?*const Catalog.Snapshot) = .init(null),

    // Writers of `_catalog` only, and the snapshots they replaced: a reader may
    // still be resolving against one, so they are freed with the pool. A pool
    // replaces its snapshot once per registration or per batch of types it had
    // not seen, both bounded by the types its database has.
    _catalog_mutex: pg_compat.Mutex align(std.atomic.cache_line) = .{},
    _catalog_retired: std.ArrayList(*const Catalog.Snapshot) = .empty,

    /// This pool's database's extension type OIDs.
    pub fn extensionOids(self: *const Pool) lib.types.ExtensionOids {
        return .{
            .vector = self._ext_vector_oid.load(.acquire),
            .hstore = self._ext_hstore_oid.load(.acquire),
        };
    }

    /// Record the OID this pool's database gave pgvector's `vector`.
    pub fn setVectorOid(self: *Pool, oid: i32) void {
        self._ext_vector_oid.store(oid, .release);
    }

    /// Record the OID this pool's database gave hstore's `hstore`.
    pub fn setHstoreOid(self: *Pool, oid: i32) void {
        self._ext_hstore_oid.store(oid, .release);
    }

    /// The types this pool's database has named so far.
    pub fn typeCatalog(self: *const Pool) ?*const Catalog.Snapshot {
        return self._catalog.load(.acquire);
    }

    /// Record types this pool's database named — an enum and its array at
    /// registration, or the catalogue's answer for OIDs a result carried.
    pub fn publishTypes(self: *Pool, adds: []const Catalog.Entry) error{OutOfMemory}!void {
        self._catalog_mutex.lock();
        defer self._catalog_mutex.unlock();
        return self.publishTypesLocked(adds);
    }

    fn publishTypesLocked(self: *Pool, adds: []const Catalog.Entry) error{OutOfMemory}!void {
        const old = self._catalog.load(.acquire);
        try self._catalog_retired.ensureUnusedCapacity(self._allocator, 1);
        const next = try Catalog.Snapshot.merge(self._allocator, old, adds);
        self._catalog.store(next, .release);
        if (old) |o| self._catalog_retired.appendAssumeCapacity(o);
    }

    /// Each column's type for a statement whose columns are `oids`, from this
    /// pool's snapshot, allocated in `alloc`. Empty when every column has an
    /// arm of its own, which is the common statement: one pointer load and a
    /// switch per column, no allocation.
    ///
    /// A column of a type the snapshot does not name yet is asked of the
    /// database's catalogue once, on a connection of its own (the statement's
    /// connection is mid-protocol), and the answer is kept for every later
    /// statement on this pool. A catalogue that cannot be read leaves those
    /// columns to the renderers' fallback, as they were before it was asked.
    /// Whether a column of `oid` is rendered by a decoder that needs no
    /// catalogue answer: a type with a fixed arm, or an extension type this
    /// pool registered (vector, hstore). A registered extension OID reaches its
    /// own decoder whatever `pg_type` says of it — its class there (an enum, a
    /// composite) must never turn it into text.
    fn decodedWithoutCatalog(self: *Pool, oid: i32) bool {
        if (Catalog.hasArm(oid)) return true;
        if (oid == 0) return false;
        return oid == self._ext_vector_oid.load(.acquire) or oid == self._ext_hstore_oid.load(.acquire);
    }

    pub fn columnTypes(self: *Pool, alloc: Allocator, oids: []const i32) error{OutOfMemory}![]const Catalog.ColumnType {
        var snap = self.typeCatalog();
        var any = false;
        var unresolved = false;
        for (oids) |oid| {
            if (self.decodedWithoutCatalog(oid)) continue;
            any = true;
            const known = if (snap) |sn| sn.find(oid) != null else false;
            if (!known) {
                unresolved = true;
                break;
            }
        }
        if (!any) return &.{};
        if (unresolved) {
            self.fetchTypes(oids);
            snap = self.typeCatalog();
        }
        const out = try alloc.alloc(Catalog.ColumnType, oids.len);
        for (oids, out) |oid, *ct| {
            ct.* = if (self.decodedWithoutCatalog(oid)) .{} else if (snap) |sn| (sn.find(oid) orelse .{}) else .{};
        }
        return out;
    }

    /// Ask the catalogue about every OID in `oids` the snapshot does not name
    /// and publish the answers. Serialised under `_catalog_mutex`, so threads
    /// that meet the same new type at once ask once.
    fn fetchTypes(self: *Pool, oids: []const i32) void {
        // The catalogue is read on a connection of its own while
        // `_catalog_mutex` is held, so the blocking section encloses the lock
        // (blocking.zig): a thread that met a new type waits on the wire with
        // nothing held, and so does every thread queued behind it on the lock.
        const section = pg_compat.blocking.begin();
        defer section.end();
        self._catalog_mutex.lock();
        defer self._catalog_mutex.unlock();
        const allocator = self._allocator;
        const snap = self._catalog.load(.acquire);
        var missing: std.ArrayList(i32) = .empty;
        defer missing.deinit(allocator);
        for (oids) |oid| {
            if (self.decodedWithoutCatalog(oid)) continue;
            if (snap) |sn| if (sn.find(oid) != null) continue;
            if (std.mem.findScalar(i32, missing.items, oid) != null) continue;
            missing.append(allocator, oid) catch return self.noteCatalogFailure();
        }
        if (missing.items.len == 0) return;
        const entries = self.queryTypes(missing.items) catch |err| {
            std.debug.print("[HYPER] pool: reading pg_type for {d} column type(s) failed: {}\n", .{ missing.items.len, err });
            return self.noteCatalogFailure();
        };
        defer allocator.free(entries);
        self.publishTypesLocked(entries) catch return self.noteCatalogFailure();
    }

    /// Report one failed catalogue lookup to the embedder (`Opts.on_catalog_failure`).
    fn noteCatalogFailure(self: *const Pool) void {
        if (self._opts.on_catalog_failure) |hook| hook();
    }

    /// The catalogue's answer for `missing`, one entry per OID. An OID the
    /// catalogue does not list (a type dropped since the statement was
    /// described) is recorded as `other`, so it is not asked about again.
    fn queryTypes(self: *Pool, missing: []const i32) ![]Catalog.Entry {
        const allocator = self._allocator;
        var sql: std.ArrayList(u8) = .empty;
        defer sql.deinit(allocator);
        try sql.appendSlice(allocator, "SELECT t.oid::integer, t.typtype::text, t.typcategory::text, " ++
            "COALESCE(e.typtype::text, ''), COALESCE(e.typcategory::text, '') " ++
            "FROM pg_catalog.pg_type t LEFT JOIN pg_catalog.pg_type e " ++
            "ON t.typcategory = 'A' AND e.oid = t.typelem WHERE t.oid IN (");
        for (missing, 0..) |oid, i| {
            if (i > 0) try sql.append(allocator, ',');
            // A wire OID is PostgreSQL's unsigned oid read as an i32.
            try sql.print(allocator, "{d}", .{@as(u32, @bitCast(oid))});
        }
        try sql.append(allocator, ')');

        const entries = try allocator.alloc(Catalog.Entry, missing.len);
        errdefer allocator.free(entries);
        for (missing, entries) |oid, *e| e.* = .{ .oid = oid, .type = .{ .class = .other } };

        const conn = try newConnection(self, false);
        defer {
            conn.deinit();
            allocator.destroy(conn);
        }
        var result = try conn.query(sql.items, .{});
        defer result.deinit();
        while (try result.next()) |type_row| {
            const oid = try type_row.get(i32, 0);
            const typtype = try type_row.get([]const u8, 1);
            const cat = try type_row.get([]const u8, 2);
            const et = try type_row.get([]const u8, 3);
            const ecat = try type_row.get([]const u8, 4);
            const ct = Catalog.columnTypeOf(firstByte(typtype), firstByte(cat), firstByte(et), firstByte(ecat));
            for (missing, entries) |m, *e| {
                if (m == oid) e.type = ct;
            }
        }
        return entries;
    }

    fn firstByte(s: []const u8) u8 {
        return if (s.len > 0) s[0] else 0;
    }

    pub const Opts = struct {
        size: u16 = 10,
        auth: Conn.AuthOpts = .{},
        connect: Conn.Opts = .{},
        // How long `acquire` waits for a connection to come free, in
        // milliseconds. A budget of its own: the connect budget is
        // `connect.connect_timeout_ms`, and a pool whose waiters may queue for
        // a minute still wants a dead host found in seconds.
        timeout: u32 = 10 * std.time.ms_per_s,
        // How many connections the pool opens BEFORE init returns. The rest of
        // `size` is opened on demand, by the acquire that actually needs one.
        //
        // Opening the whole pool up front makes init cost proportional to
        // `size` rather than to the work the process does: the postmaster
        // accepts every socket instantly and then forks backends serially, so
        // simultaneous pool inits queue behind each other's forks. Many
        // processes starting at once (a parallel test suite, a rolling deploy,
        // a fleet restart) push the last connections past the connect timeout
        // and fail pool init outright — for connections the process was never
        // going to use.
        //
        // `null` means "the safe minimum": open enough to prove the host,
        // credentials and database are real, and grow from there. A caller
        // that wants a pre-warmed pool asks for one explicitly.
        connect_on_init_count: ?u16 = null,
        // Rotation: a connection that has served this many statements, or
        // lived this many seconds, is replaced (`rotationDue`). Null is no
        // rotation by that rule; a value is at least 1 (the bridge refuses 0).
        max_queries_per_conn: ?u64 = null,
        max_conn_lifetime: ?i64 = null,
        // Called once each time this pool could not learn from its database's
        // catalogue what a column's type is (the query failed, or an
        // allocation for it did). The columns fall back to the renderers'
        // fallback for that statement and the next statement asks again, so
        // the failure leaves no trace in any value; this is how an embedder
        // counts it. Null in embedded use.
        on_catalog_failure: ?*const fn () void = null,
    };

    /// How the newest connection a pool opened is carried (`Pool._last`).
    pub const LastConnect = struct {
        opened: bool = false,
        host_index: u8 = 0,
        tls: bool = false,
        gss: bool = false,
        tls_version_len: u8 = 0,
        // bounded: 16 bytes; OpenSSL's protocol names are at most 7 ("TLSv1.3"), and
        // newConnection copies at most the buffer's length.
        tls_version: [16]u8 = undefined,

        pub fn tlsVersion(self: *const LastConnect) []const u8 {
            return self.tls_version[0..self.tls_version_len];
        }
    };

    /// The pool's newest connection: its host (``host:port``, or a socket
    /// directory) and how it is carried. ``opened`` false until one is.
    pub fn lastConnect(self: *Pool) LastConnect {
        self._mutex.lock();
        defer self._mutex.unlock();
        return self._last;
    }

    pub const Stats = struct {
        size: usize,
        available: usize,
        missing: usize,
        in_use: usize,
        // Contention instrumentation (task #193)
        waiters: usize,
        max_waiters: usize,
        wait_count: u64,
        wait_total_ns: u64,
        wait_max_ns: u64,
        acquire_count: u64,
        timeout_count: u64,
        closed_count: u64,
        stale_release_count: u64,
        // The two budgets as configured: a connect (name lookup, handshake,
        // retries), and the wait in `acquire` for a connection to come free.
        acquire_timeout_ms: u32,
        connect_timeout_ms: u32,
    };

    /// `opts` with every string it references duplicated into `aa`.
    fn ownedOpts(aa: Allocator, opts: Opts) !Opts {
        var owned = opts;
        if (opts.connect.host) |h| owned.connect.host = try aa.dupe(u8, h);
        const hosts = try aa.alloc(lib.conn.Host, opts.connect.hosts.len);
        for (opts.connect.hosts, hosts) |src, *dst| dst.* = .{
            .host = try aa.dupe(u8, src.host),
            .port = src.port,
            .hostaddr = if (src.hostaddr) |addr| try aa.dupe(u8, addr) else null,
            .passfile_password = if (src.passfile_password) |pw| try aa.dupe(u8, pw) else null,
        };
        owned.connect.hosts = hosts;
        // The TLS paths are read once, when the pool's context is built (by
        // its first TLS connection, which may come long after init); the
        // copies keep them readable and describable for the pool's life.
        const tls_in = opts.connect.tls;
        if (tls_in.rootcert) |v| owned.connect.tls.rootcert = try aa.dupe(u8, v);
        if (tls_in.cert) |v| owned.connect.tls.cert = try aa.dupe(u8, v);
        if (tls_in.key) |v| owned.connect.tls.key = try aa.dupe(u8, v);
        if (tls_in.password) |v| owned.connect.tls.password = try aa.dupe(u8, v);
        if (tls_in.crl) |v| owned.connect.tls.crl = try aa.dupe(u8, v);
        if (tls_in.crldir) |v| owned.connect.tls.crldir = try aa.dupe(u8, v);
        // The GSSAPI service name: every GSS connection (and its cancel)
        // names the server's principal by it.
        owned.connect.gss.srvname = try aa.dupe(u8, opts.connect.gss.srvname);
        owned.auth.gss.srvname = try aa.dupe(u8, opts.auth.gss.srvname);
        owned.auth.username = try aa.dupe(u8, opts.auth.username);
        if (opts.auth.password) |p| owned.auth.password = try aa.dupe(u8, p);
        if (opts.auth.database) |d| owned.auth.database = try aa.dupe(u8, d);
        if (opts.auth.application_name) |n| owned.auth.application_name = try aa.dupe(u8, n);
        if (opts.auth.startup_parameters) |params| {
            var copy = std.StringHashMap([]const u8).init(aa);
            try copy.ensureTotalCapacity(params.count());
            var it = params.iterator();
            while (it.next()) |entry| {
                copy.putAssumeCapacity(try aa.dupe(u8, entry.key_ptr.*), try aa.dupe(u8, entry.value_ptr.*));
            }
            owned.auth.startup_parameters = copy;
        }
        return owned;
    }

    pub fn init(allocator: Allocator, opts: Opts) !*Pool {
        var arena = std.heap.ArenaAllocator.init(allocator);
        const aa = arena.allocator();
        errdefer arena.deinit();

        const pool = try aa.create(Pool);
        const size = opts.size;
        const conns = try aa.alloc(*Conn, size);

        // Every string the options point at is copied into the pool's own
        // arena: the pool reads them for as long as it lives (every connection
        // opened on demand, every reconnect, the LISTEN connection), which only
        // its last reference decides, and `deinit` frees them with the arena.
        // The caller's copies are the caller's to free the moment this returns.
        const opts_copy = try ownedOpts(aa, opts);
        // Clamp to [1, size]: at least one connection so a bad host, a refused
        // role or a missing database is reported by init rather than by the
        // first query, and never more than the pool can hold.
        const requested_eager = opts.connect_on_init_count orelse DEFAULT_CONNECT_ON_INIT;
        const connect_on_init_count = @min(@max(requested_eager, 1), size);

        pool.* = .{
            ._mutex = .{},
            ._conns = conns,
            ._arena = arena,
            ._opts = opts_copy,
            // One TLS context for every connection the pool will open, built
            // from the pool's own copy of the options by the first connection
            // that negotiates TLS — never, for a server that answers the
            // SSLRequest with N. A file it reads that is missing or unusable
            // fails that connect by name, and the first connect is init's own.
            ._tls = TlsSource.init(allocator, opts_copy.connect.tls),
            ._missing = 0,
            ._allocator = allocator,
            ._available = connect_on_init_count,
            ._reconnector = Reconnector.init(pool),
            // bounded: opts.timeout is the pool acquire timeout in milliseconds,
            // validated non-negative and capped by the Python side before the
            // options struct is built.
            ._timeout = @as(u64, @intCast(opts.timeout)) * std.time.ns_per_ms,
        };

        var opened_connections: usize = 0;
        errdefer {
            // Stop the reconnector first: if a lazy-start reconnect() spawned the
            // background thread, it holds a *Pool that arena.deinit() is about to
            // free (later reconnect → UAF). stop() joins it (no-op if never
            // spawned). Then mirror deinit(): each Conn is heap-allocated via
            // newConnection(pool._allocator), so it must be destroy()'d, not just
            // deinit()'d, or the Conn struct leaks.
            pool._reconnector.stop();
            for (0..opened_connections) |i| {
                conns[i].deinit();
                allocator.destroy(conns[i]);
            }
            // A context the first connects built is the pool's to free, like
            // the connections they opened.
            pool._tls.deinit();
        }

        for (0..connect_on_init_count) |i| {
            conns[i] = try newConnection(pool, true);
            // Resident in the free-list: a fresh connection's lease is even (0).
            opened_connections += 1;
        }

        // The remaining slots stay EMPTY. `_missing` is the authoritative count
        // of slots with no connection behind them, and `acquire` fills one the
        // moment a caller needs a connection the free-list cannot supply — so
        // the pool grows to the concurrency the process actually reaches
        // instead of to the ceiling it was configured with.
        pool._missing = size - connect_on_init_count;

        return pool;
    }

    pub fn deinit(self: *Pool) void {
        self._reconnector.stop();
        const allocator = self._allocator;
        // Destroy ONLY the connections resident in the free-list —
        // conns[0..available]. `acquire` advances the stack pointer WITHOUT
        // clearing the vacated slot, so a checked-out connection's pointer
        // lingers at its old index. If it was leaked (never returned — e.g. a
        // cancelled pinned transaction) that stale copy duplicates a connection
        // a later return shifted down into the live range, and freeing every
        // slot would double-free it ("double free or corruption"). The live
        // range holds each resident connection exactly once (the lease keeps a
        // duplicate from entering it; unfilled lazy-init slots sit beyond
        // `available` holding undefined pointers). Checked-out connections are
        // their holder's responsibility — leaked here rather than double-freed.
        // When teardown runs via unref() the point is moot: every checkout
        // holds a pool reference, so the last-reference deinit runs only once
        // every connection has come home.
        for (self._conns[0..self._available]) |conn| {
            conn.deinit();
            allocator.destroy(conn);
        }
        self._tls.deinit();
        if (self._catalog.load(.acquire)) |snap| snap.destroy(allocator);
        for (self._catalog_retired.items) |snap| snap.destroy(allocator);
        self._catalog_retired.deinit(allocator);
        self._arena.deinit();
    }

    /// Mark the pool as closing and wake every thread waiting in `acquire`.
    ///
    /// A waiter re-reads the flag each time it wakes and leaves with
    /// `error.PoolClosed`, and an `acquire` that starts after this returns the
    /// same without waiting. Without the wakeup a thread already parked in
    /// the condition wait slept out its whole acquire timeout on a pool nobody
    /// would ever return a connection to. For holders of checked-out
    /// connections the flag stays advisory (they release lazily); acquire and
    /// release themselves stay valid until the last reference drops.
    ///
    /// The flag is stored and every waiter signalled with `_mutex` held: a waiter
    /// reads the flag under that lock and lets go of it only inside the wait,
    /// so no waiter can read "open" and then miss the wakeup. Taking the lock
    /// on an attached thread is safe for the reason `stats` relies on: no
    /// holder of `_mutex` ever waits to take a thread state back while it
    /// holds it (the waits under it run in sections begun before it).
    pub fn markClosing(self: *Pool) void {
        self._mutex.lock();
        self._closing.store(true, .release);
        self.wakeAllLocked();
        self._mutex.unlock();
    }

    /// Signal every queued waiter so each looks at the pool again. `_mutex`
    /// held.
    fn wakeAllLocked(self: *Pool) void {
        var it = self._queue_head;
        while (it) |w| : (it = w.next) w.cond.signal();
    }

    fn enqueueLocked(self: *Pool, w: *AcquireWaiter) void {
        w.prev = self._queue_tail;
        w.next = null;
        if (self._queue_tail) |tail| tail.next = w else self._queue_head = w;
        self._queue_tail = w;
    }

    fn dequeueLocked(self: *Pool, w: *AcquireWaiter) void {
        if (w.prev) |p| p.next = w.next else self._queue_head = w.next;
        if (w.next) |n| n.prev = w.prev else self._queue_tail = w.prev;
        w.prev = null;
        w.next = null;
    }

    /// The oldest waiter, taken off the queue — or null when none waits or
    /// the pool is closing (a closing pool hands out nothing more; its
    /// waiters are leaving with `error.PoolClosed`). `_mutex` held.
    fn popWaiterLocked(self: *Pool) ?*AcquireWaiter {
        if (self._closing.load(.acquire)) return null;
        const w = self._queue_head orelse return null;
        self.dequeueLocked(w);
        return w;
    }

    /// Put a connection that is coming back into circulation: into the
    /// oldest waiter's hands if anyone waits, otherwise onto the free-list.
    /// False when neither could take it — the free-list already holds the
    /// pool's full capacity (an over-release; a waiter exists only while the
    /// free-list is empty, so that case never had one). `_mutex` held.
    ///
    /// The waiter gets the connection with a pool reference of its own, the
    /// one every checkout holds; the giver keeps whatever reference it had.
    fn handOffOrParkLocked(self: *Pool, conn: *Conn) bool {
        if (self.popWaiterLocked()) |w| {
            handOut(conn); // the waiter's own lease — the giver's is spent
            self.retain();
            w.grant = .{ .conn = conn };
            w.cond.signal();
            return true;
        }
        const available = self._available;
        if (available >= self._conns.len) return false;
        // Resident: its lease is even (the release that brought it back
        // ended the checkout, or it is fresh from a connect).
        self._conns[available] = conn;
        self._available = available + 1;
        return true;
    }

    /// Give back an empty slot whose connect failed (or whose connection was
    /// destroyed and not replaced): the oldest waiter gets it to connect
    /// into, otherwise it is counted missing for the next acquire or the
    /// reconnector to fill. `_mutex` held.
    fn returnSlotLocked(self: *Pool) void {
        if (self.popWaiterLocked()) |w| {
            w.grant = .slot;
            w.cond.signal();
            return;
        }
        self._missing += 1;
    }

    /// Wake every thread waiting in `acquireUnless` so each asks its
    /// `hopeless` question again. For the caller that has just made a waiter's
    /// wait hopeless without returning a connection — taking one out of
    /// circulation for good — since no `release` will ever wake it. Taken
    /// under `_mutex` for the reason `markClosing` is: a waiter asks under the
    /// lock and lets go of it only inside the wait, so a change made before
    /// this call is either seen by the waiter's question or followed by this
    /// wakeup while it waits. Costs a lock round trip only; a pool with no
    /// waiter signals nothing.
    pub fn wakeWaiters(self: *Pool) void {
        self._mutex.lock();
        self.wakeAllLocked();
        self._mutex.unlock();
    }

    pub fn isClosing(self: *const Pool) bool {
        return self._closing.load(.acquire);
    }

    /// Take a strong reference. The caller must either already hold a
    /// reference, or hold the lock of the registry the pool is published in
    /// (so the owner's reference provably still exists).
    pub fn retain(self: *Pool) void {
        const prev = self._refs.fetchAdd(1, .acq_rel);
        std.debug.assert(prev > 0);
    }

    /// Drop a reference; the last one tears the pool down. Callers must not
    /// touch the pool after this returns. Safe from any thread EXCEPT the
    /// reconnector's own (deinit joins that thread — see releaseInsert, which
    /// is why the reconnector's refill path never drops a reference).
    pub fn unref(self: *Pool) void {
        const prev = self._refs.fetchSub(1, .acq_rel);
        std.debug.assert(prev > 0);
        if (prev == 1) self.deinit();
    }

    /// Leave the wait: off the queue, and the wait's accounting closed out.
    /// Called with `_mutex` held, on every path a still-queued waiter leaves
    /// by, so `_waiters` never drifts and no giver ever finds a waiter that
    /// has gone.
    fn leaveQueueLocked(self: *Pool, w: *AcquireWaiter, wait_start_ns: i128) void {
        self.dequeueLocked(w);
        self.endWait(wait_start_ns);
    }

    /// Close out a wait's accounting. Called with `_mutex` held, once per
    /// wait, on the path that ends it.
    fn endWait(self: *Pool, wait_start_ns: i128) void {
        self._waiters -= 1;
        // @max(0, ...): nanoTimestamp reads the wall clock, which can step
        // backwards (NTP, a suspend/resume). A negative difference @intCast to
        // u64 is about eighteen quintillion nanoseconds added to the pool's
        // total wait and set as its maximum, which is a statistic no operator
        // can recover from. A wait that measured backwards took no time.
        // checked: @max(0, ...) makes the difference non-negative before the cast, which is the
        // whole point of it being there.
        const elapsed: u64 = @intCast(@max(0, @import("pg.zig").nanoTimestamp() - wait_start_ns));
        self._wait_total_ns += elapsed;
        if (elapsed > self._wait_max_ns) self._wait_max_ns = elapsed;
    }

    /// Whether an IDLE connection's socket has anything to say. A healthy
    /// idle connection has nothing to read: the server speaks on it only in
    /// answer to a query, or to end the session (a FATAL "terminating
    /// connection" when its backend is killed, EOF or a hang-up when the
    /// server goes away). One zero-timeout poll, so it costs a syscall and
    /// never waits. A poll that fails (-1) counts as spoken: replacing a
    /// connection is cheap, handing out a broken one is not.
    fn idleConnectionHasSpoken(conn: *Conn) bool {
        // One zero-timeout poll (a failed poll counts as spoken). Over TLS a
        // readable socket may hold only a protocol record with no data in it
        // (a session ticket), which is not the server speaking.
        return conn._stream.idleHasSpoken();
    }

    /// Take the top of the free-list. `_mutex` held on entry, released on
    /// return.
    fn takeResidentLocked(self: *Pool) *Conn {
        const index = self._available - 1;
        const conn = self._conns[index];
        self._available = index;
        self._acquire_count += 1;
        handOut(conn); // no longer resident: the caller's lease begins
        // The checkout itself holds a pool reference: the pool stays alive
        // until this connection comes back, even if the owner closes the pool
        // while the connection is out working on another thread.
        self.retain();
        self._mutex.unlock();
        return conn;
    }

    /// Open a connection into a slot this caller has already claimed (taken
    /// from `_missing`, or granted by `returnSlotLocked`). Called WITHOUT
    /// `_mutex`: a connect is a network round trip. A failed connect gives the
    /// slot back — to the oldest waiter if one waits, which then tries in turn.
    fn connectIntoClaimedSlot(self: *Pool) !*Conn {
        const conn = newConnection(self, true) catch |err| {
            self._mutex.lock();
            self.returnSlotLocked();
            self._mutex.unlock();
            return err;
        };
        handOut(conn); // fresh (lease 0): the caller's lease begins
        self._mutex.lock();
        self._acquire_count += 1;
        self._mutex.unlock();
        self.retain();
        return conn;
    }

    /// Begin a checkout of `conn`: its lease goes from even (not held) to
    /// the next odd value, which is the new holder's token (`Conn.lease()`).
    /// Only the pool hands a connection out, and only a connection it holds
    /// (resident, fresh, or coming back from a release that won its lease),
    /// so the lease is even here and nobody else is bumping it.
    fn handOut(conn: *Conn) void {
        const prev = conn._lease.fetchAdd(1, .acq_rel);
        std.debug.assert(prev & 1 == 0);
    }

    pub fn acquire(self: *Pool) !*Conn {
        return self.acquireUnless({}, neverHopeless);
    }

    fn neverHopeless(_: void, _: usize) bool {
        return false;
    }

    /// `acquire`, refusing with `error.PoolUndersized` instead of waiting
    /// whenever `hopeless(ctx, size)` says no connection will ever come back
    /// to this caller.
    ///
    /// Asked under `_mutex` every time the caller finds nothing to take and is
    /// about to wait — the first time and after every wakeup — so a caller
    /// that parked while the pool could still have answered it is refused the
    /// moment it can no longer be, provided whoever made it hopeless calls
    /// `wakeWaiters` after making it so. The owner of that knowledge is the
    /// caller (the pool cannot see who holds its connections, or for how
    /// long); the pool's part is to ask at the one point a wait begins.
    ///
    /// A caller that finds other callers already waiting joins the end of
    /// their queue even when it could have raced them for the next release:
    /// connections coming back go to the oldest waiter (see `AcquireWaiter`), so a
    /// wait is bounded by the queue ahead of it, and times out only when the
    /// queue does not move for the whole acquire timeout.
    pub fn acquireUnless(self: *Pool, ctx: anytype, comptime hopeless: fn (@TypeOf(ctx), usize) bool) !*Conn {
        // One blocking section for the whole acquire, begun before `_mutex` is
        // taken: the wait for a connection is a condition wait under that lock,
        // and growing the pool is a connect. Taking the thread back happens
        // only after the lock is released (blocking.zig says why that order).
        const section = pg_compat.blocking.begin();
        defer section.end();
        const size = self._conns.len;
        // checked: _timeout is the pool's configured acquire timeout in nanoseconds, set from a
        // u32 millisecond setting, so it is far inside i64.
        const deadline = @import("pg.zig").nanoTimestamp() + @as(i64, @intCast(self._timeout));

        self._mutex.lock();

        // A closing pool hands out nothing more: its owner has let go of it,
        // and a connection taken now would only be parked again at release.
        if (self._closing.load(.acquire)) {
            self._closed_count += 1;
            self._mutex.unlock();
            return error.PoolClosed;
        }

        // Nobody is waiting ahead of this caller, so what the pool holds is
        // its to take. (While anyone waits the free-list is empty and no slot
        // is missing — whatever comes back goes to the queue — so a caller
        // arriving then has nothing to take and goes to the end of it.)
        if (self._queue_head == null) {
            if (self._available > 0) {
                const resident = self._conns[self._available - 1];
                if (!idleConnectionHasSpoken(resident)) return self.takeResidentLocked();
                // The server wrote to a connection nobody was using: it ended
                // the session (a terminated backend, a server restart) or the
                // socket hung up. Handed out, it would fail its holder's first
                // statement with an error about a connection the holder never
                // used. Its slot is this caller's to connect into instead:
                // taken off the free list here, the connection torn down and
                // the new one opened without the lock.
                self._available -= 1;
                self._mutex.unlock();
                lib.metrics.poolDirty();
                lib.metrics.connectionReplaced(.server_closed);
                resident.deinit();
                self._allocator.destroy(resident);
                return self.connectIntoClaimedSlot();
            }
            // Nothing resident. If the pool still owns a slot that has never
            // been filled, fill it HERE — for the caller that actually needs
            // a connection — instead of at init. Claiming the slot from
            // `_missing` under the lock is what bounds growth to `size`: two
            // threads growing concurrently take two different slots, and a
            // failed handshake gives its slot back.
            if (self._missing > 0) {
                self._missing -= 1;
                self._mutex.unlock();
                return self.connectIntoClaimedSlot();
            }
        }

        // Every slot is filled and every connection is checked out (or the
        // pool was configured with no slots at all).
        if (size == 0) {
            self._mutex.unlock();
            return error.PoolExhausted;
        }

        // Nothing to hand out, nothing left to grow into, and the caller says
        // nothing it is waiting for will ever be given back: a wait here would
        // run to its deadline with no release to end it.
        if (hopeless(ctx, size)) {
            self._mutex.unlock();
            return error.PoolUndersized;
        }

        lib.metrics.poolEmpty();

        var me: AcquireWaiter = .{};
        const wait_start_ns = @import("pg.zig").nanoTimestamp();
        self.enqueueLocked(&me);
        self._waiters += 1;
        if (self._waiters > self._max_waiters) self._max_waiters = self._waiters;
        self._wait_count += 1;

        while (true) {
            // A grant was made under this lock and took this waiter off the
            // queue as it was made; it is the answer whatever else has
            // happened since (a close, a deadline passing while the lock was
            // being retaken). The connection is already this caller's.
            switch (me.grant) {
                .conn => |conn| {
                    self.endWait(wait_start_ns);
                    self._acquire_count += 1;
                    self._mutex.unlock();
                    return conn;
                },
                .slot => {
                    self.endWait(wait_start_ns);
                    self._mutex.unlock();
                    return self.connectIntoClaimedSlot();
                },
                .none => {},
            }

            // Read at every pass under `_mutex`, which `markClosing` stores it
            // under and wakes the queue under, so a waiter woken by the close
            // leaves here rather than at its deadline.
            if (self._closing.load(.acquire)) {
                self.leaveQueueLocked(&me, wait_start_ns);
                self._closed_count += 1;
                self._mutex.unlock();
                return error.PoolClosed;
            }
            if (hopeless(ctx, size)) {
                self.leaveQueueLocked(&me, wait_start_ns);
                self._mutex.unlock();
                return error.PoolUndersized;
            }

            const now = @import("pg.zig").nanoTimestamp();
            if (now >= deadline) {
                self.leaveQueueLocked(&me, wait_start_ns);
                self._timeout_count += 1;
                self._mutex.unlock();
                return error.Timeout;
            }
            // checked: the branch just above returns error.Timeout for now >= deadline, so
            // the difference is positive here.
            const remaining_ns: u64 = @intCast(deadline - now);

            // A timed-out or spurious wake is not itself the answer: the loop
            // head re-reads the grant, the pool state and the deadline, so a
            // genuine expiry leaves through the `now >= deadline` branch above
            // with the waiter off the queue and its accounting closed out.
            me.cond.timedWait(&self._mutex, remaining_ns) catch {};
        }
    }

    /// Why `release` gave nothing back.
    pub const ReleaseError = error{
        /// `lease` is not the token of the checkout that holds the connection
        /// now: this checkout was already given back (a duplicate release),
        /// or the connection has since been handed to another holder (a
        /// stale release). Nothing was touched; the refusal is counted in
        /// `Stats.stale_release_count`.
        StaleLease,
    };

    /// Give `conn` back under `lease`, the token its holder read with
    /// `conn.lease()` right after the acquire that handed it over.
    /// Whether `conn` has served its time: `max_queries_per_conn` statements
    /// or `max_conn_lifetime` seconds (each null = no rotation). The ONE rule, for
    /// a connection coming back to the pool (`release`, which then replaces
    /// it) and for one a thread keeps for itself (db.zig `tryThreadOwned`
    /// gives it back here before its next statement, when it is idle -- never
    /// inside a transaction block) -- so a rotation a switchover relies on
    /// reaches every connection, pooled or thread-owned.
    pub fn rotationDue(self: *const Pool, conn: *const Conn) bool {
        const opts = self._opts;
        if (opts.max_queries_per_conn) |limit| if (conn.queryCount() >= limit) return true;
        if (opts.max_conn_lifetime) |seconds| return conn.age() >= seconds;
        return false;
    }

    /// Which rotation rule a connection `rotationDue` is past: its query
    /// count, else its age.
    fn rotationReason(self: *const Pool, conn: *const Conn) lib.metrics.Replacement {
        const opts = self._opts;
        if (opts.max_queries_per_conn) |limit| if (conn.queryCount() >= limit) return .queries;
        return .lifetime;
    }

    pub fn release(self: *Pool, conn: *Conn, lease: u64) ReleaseError!void {
        // Structural release-at-most-once, per checkout. The CAS from the
        // holder's odd token to the next even value ends exactly that
        // checkout: a second release of it (two cleanup paths raced to return
        // the same pinned connection) and a release by an earlier holder
        // after the connection was handed on to a waiter both carry a token
        // that is no longer the lease, lose the CAS, and are refused by name
        // WITHOUT touching the connection — it is resident, or it is the new
        // holder's, mid-query. Accepting either would put a connection some
        // thread is using back in circulation (two threads on one PG socket)
        // or place its pointer in a second free-list slot (a double free at
        // teardown). This enforces the invariant instead of trusting every
        // caller to release exactly once across the async-cancellation +
        // thread-offload boundary (which is where it kept going wrong) — the
        // same discipline the pinned handles in db.zig keep with their
        // generation.
        //
        // Reference accounting: exactly one release per checkout drops the
        // checkout's pool reference (taken in acquire). A refused release is
        // ref-neutral — its checkout's reference was dropped by the release
        // that won.
        if (lease & 1 == 0 or conn._lease.cmpxchgStrong(lease, lease +% 1, .acq_rel, .acquire) != null) {
            _ = self._stale_release_count.fetchAdd(1, .monotonic);
            lib.metrics.poolStaleRelease();
            return error.StaleLease;
        }
        conn.err = null;

        var conn_to_add = conn;
        var needs_replace = conn._state != .idle or conn._server_closed;
        var replaced_for: lib.metrics.Replacement = if (conn._server_closed) .server_closed else .broken;

        // A closing pool's residents only get destroyed at deinit — never
        // replace or session-reset for it (spawning a fresh PG connection for
        // a pool that is being torn down is pure teardown churn). Parking the
        // connection as-is, even dirty, is safe: nothing reuses it.
        const closing = self.isClosing();

        // Check if connection should be rotated (query count or age)
        if (closing) {
            needs_replace = false;
        } else if (!needs_replace) {
            needs_replace = self.rotationDue(conn);
            if (needs_replace) replaced_for = self.rotationReason(conn);
        }

        // Session reset: clear SET variables, cursors, and LISTEN
        // subscriptions before returning the connection to the pool.
        // This prevents cross-request state pollution (e.g., one
        // handler's SET search_path leaking to the next handler that
        // gets the same connection). Does NOT touch prepared
        // statements — those are managed by the LRU stmt cache.
        //
        // If the reset fails, the connection is dirty → replace it.
        //
        // NOTE: session reset is skipped for thread-owned connections
        // (the common case for the Zig HTTP server) because thread-
        // owned slots never return to the pool — they're pinned for
        // the lifetime of the worker thread. Reset only fires on the
        // explicit pool acquire/release path used by Django integration,
        // manual `conn_acquire()`/`conn_release()`, and pool rotation.
        // Session reset: clear SET variables, cursors, and LISTEN
        // subscriptions before returning the connection to the pool.
        // Prevents cross-request state pollution. Pointless for a closing
        // pool (nothing reuses the parked connection).
        if (!closing and !needs_replace) {
            conn.resetSession() catch {
                needs_replace = true;
                replaced_for = .reset_failed;
            };
        }

        if (needs_replace) {
            lib.metrics.connectionReplaced(replaced_for);
            if (conn._state != .idle) {
                lib.metrics.poolDirty();
            }
            conn.deinit();
            self._allocator.destroy(conn);

            conn_to_add = newConnection(self, true) catch {
                // The slot is empty again: the oldest waiter gets it to
                // connect into, or the reconnector refills it.
                self._mutex.lock();
                self.returnSlotLocked();
                self._mutex.unlock();

                self._reconnector.reconnect() catch {};
                // The checkout still ended (its conn was destroyed above) —
                // drop its pool reference. Last touch of self.
                self.unref();
                return;
            };
        }

        self._mutex.lock();
        if (!self.handOffOrParkLocked(conn_to_add)) {
            // The free-list already holds the pool's full capacity of idle
            // connections, so this one has no slot. Writing past the
            // free-list would be an out-of-bounds store that smashes the
            // adjacent heap chunk (a "double free or corruption" abort on a
            // later, unrelated free — and only under ReleaseFast, where the
            // index is unchecked), so the hand-off refused it. This release
            // won its lease, so the connection is not resident anywhere (a
            // resident connection's lease is even, and no checkout token is):
            // it is surplus, ours to destroy, and the checkout it ended still
            // drops its pool reference.
            self._mutex.unlock();
            lib.metrics.poolDirty();
            conn_to_add.deinit();
            self._allocator.destroy(conn_to_add);
            self.unref();
            return;
        }
        // The connection is back in circulation: in the oldest waiter's hands
        // (with a checkout reference of its own) or resident in the free-list.
        self._mutex.unlock();
        // Drop the checkout's pool reference LAST: if the pool was closed
        // while this connection was out, this is what finally runs deinit —
        // after the conn is parked and nothing here touches self again.
        self.unref();
    }

    /// Park a connection that was created OUTSIDE any checkout (the
    /// reconnector's refill). Identical residency handling to release(), but
    /// ends no checkout, so it drops no pool reference — which also guarantees
    /// the reconnector thread can never be the one that triggers deinit
    /// (deinit joins the reconnector thread; tearing down from it would
    /// self-join). A fresh connection needs no rotation or session reset. A
    /// waiter it is handed to gets its checkout reference from the hand-off.
    fn releaseInsert(self: *Pool, conn: *Conn) void {
        self._mutex.lock();
        const taken = self.handOffOrParkLocked(conn);
        self._mutex.unlock();
        if (!taken) {
            // Pool already at capacity (a racing duplicate release overfilled
            // it) — this fresh connection has no slot; destroy it.
            conn.deinit();
            self._allocator.destroy(conn);
        }
    }

    /// The pool's TLS source, or null when its sslmode never uses TLS.
    fn tlsSource(self: *Pool) ?*TlsSource {
        return if (self._tls.enabled()) &self._tls else null;
    }

    pub fn newListener(self: *Pool) !Listener {
        const budget = if (self._opts.connect.connect_timeout_ms > 0) self._opts.connect.connect_timeout_ms else lib.conn.DEFAULT_CONNECT_BUDGET_MS;
        const deadline = pg_compat.nanoTimestamp() + @as(i128, budget) * std.time.ns_per_ms;
        var conn = try Conn.connect(self._allocator, self._opts.connect, self._opts.auth, self.tlsSource(), deadline, null);
        return Listener.adopt(&conn);
    }

    pub fn stats(self: *Pool) Stats {
        self._mutex.lock();
        defer self._mutex.unlock();

        const available = self._available;
        const missing = self._missing;
        const size = self._conns.len;

        return .{
            .size = size,
            .available = available,
            .missing = missing,
            .in_use = size - available - missing,
            .waiters = self._waiters,
            .max_waiters = self._max_waiters,
            .wait_count = self._wait_count,
            .wait_total_ns = self._wait_total_ns,
            .wait_max_ns = self._wait_max_ns,
            .acquire_count = self._acquire_count,
            .timeout_count = self._timeout_count,
            .closed_count = self._closed_count,
            .stale_release_count = self._stale_release_count.load(.monotonic),
            .acquire_timeout_ms = self._opts.timeout,
            .connect_timeout_ms = self._opts.connect.connect_timeout_ms,
        };
    }

    pub fn exec(self: *Pool, sql: []const u8, values: anytype) !?i64 {
        return self.execOpts(sql, values, .{});
    }

    pub fn execOpts(self: *Pool, sql: []const u8, values: anytype, opts: Conn.QueryOpts) !?i64 {
        var conn = try self.acquire();
        const lease = conn.lease();
        // This scope is the checkout's only holder, so the release cannot be
        // refused; were it, the pool has counted it and there is nothing to undo.
        defer self.release(conn, lease) catch {};
        return conn.execOpts(sql, values, opts);
    }

    pub fn query(self: *Pool, sql: []const u8, values: anytype) !*Result {
        return self.queryOpts(sql, values, .{});
    }

    pub fn queryOpts(self: *Pool, sql: []const u8, values: anytype, opts_: Conn.QueryOpts) !*Result {
        var opts = opts_;
        var conn = try self.acquire();
        opts.release_lease = conn.lease();
        // F4: NO `errdefer self.release(conn, ...)` here. With release_lease
        // set, conn.queryOpts owns the release on BOTH exits — it releases on
        // every error path (F5), and on success the returned Result releases
        // via result.deinit(). An errdefer here would be a second release of
        // the same checkout (refused by its lease, but a bug all the same).
        return conn.queryOpts(sql, values, opts);
    }

    pub fn row(self: *Pool, sql: []const u8, values: anytype) !?QueryRow {
        return self.rowOpts(sql, values, .{});
    }

    pub fn rowUnsafe(self: *Pool, sql: []const u8, values: anytype) !?QueryRowUnsafe {
        return self.rowUnsafeOpts(sql, values, .{});
    }

    pub fn rowOpts(self: *Pool, sql: []const u8, values: anytype, opts_: Conn.QueryOpts) !?QueryRow {
        var opts = opts_;
        var conn = try self.acquire();
        opts.release_lease = conn.lease();
        return conn.rowOpts(sql, values, opts);
    }

    pub fn rowUnsafeOpts(self: *Pool, sql: []const u8, values: anytype, opts_: Conn.QueryOpts) !?QueryRowUnsafe {
        var opts = opts_;
        var conn = try self.acquire();
        opts.release_lease = conn.lease();
        return conn.rowUnsafeOpts(sql, values, opts);
    }
};

const Reconnector = struct {
    // number of connections that the pool is missing, i.e. how many need to be
    // reconnected
    count: usize,

    // when stop is called, this is set to true
    stopped: bool,

    pool: *Pool,
    mutex: pg_compat.Mutex,

    // the thread, if any, that the monitor is running in
    thread: ?std.Thread,

    fn init(pool: *Pool) Reconnector {
        return .{
            .pool = pool,
            .count = 0,
            .mutex = .{},
            .stopped = false,
            .thread = null,
        };
    }

    fn run(self: *Reconnector) void {
        const pool = self.pool;
        const retry_delay = 2 * std.time.ns_per_s;

        // F6: NO `defer self.mutex.unlock()`. Each iteration unlocks the mutex
        // before the `stopped` check and re-locks only on the paths that loop
        // back (transient-connect retry, successful reconnect). The stopped
        // early-return exits with the mutex already UNLOCKED — a deferred
        // unlock would then run on an unowned mutex (double-unlock UB, racing
        // Pool.deinit -> stop). So every exit path unlocks explicitly, exactly
        // once, matching the lock state it is actually in.
        self.mutex.lock();
        loop: while (self.count > 0) {
            const stopped = self.stopped;
            self.mutex.unlock();
            if (stopped == true) {
                // mutex already unlocked above — nothing to release.
                return;
            }

            // Claim the empty slot BEFORE connecting, the same way `acquire`
            // does when it grows the pool on demand. `_missing` is the single
            // authoritative count of slots with no connection behind them; a
            // refill that connected first and decremented after could race a
            // demand-grow into creating one connection more than `size`.
            // Finding nothing to claim means demand already filled the slot,
            // so this refill has no work left.
            pool._mutex.lock();
            if (pool._missing == 0) {
                pool._mutex.unlock();
                self.mutex.lock();
                self.count -= 1;
                continue :loop;
            }
            pool._missing -= 1;
            pool._mutex.unlock();

            const conn = newConnection(pool, false) catch {
                pool._mutex.lock();
                pool.returnSlotLocked();
                pool._mutex.unlock();
                pg_compat.sleep(retry_delay);
                self.mutex.lock();
                continue :loop;
            };

            // Ref-neutral insert (NOT conn.release(): that would drop a
            // checkout reference this fresh connection never took, and could
            // make THIS thread the last-unref → deinit → self-join).
            pool.releaseInsert(conn);
            self.mutex.lock();
            self.count -= 1;
        }

        // Loop condition (count == 0) was re-checked with the mutex held, so we
        // still own it here. Release it explicitly on this exit path.
        self.thread.?.detach();
        self.thread = null;
        self.mutex.unlock();
    }

    fn stop(self: *Reconnector) void {
        self.mutex.lock();
        self.stopped = true;
        self.mutex.unlock();
        if (self.thread) |thrd| {
            // The reconnect thread may be mid-connect or in its retry sleep;
            // joining it is a wait like any other (blocking.zig).
            const section = pg_compat.blocking.begin();
            defer section.end();
            thrd.join();
        }
    }

    fn reconnect(self: *Reconnector) !void {
        self.mutex.lock();
        defer self.mutex.unlock();
        self.count += 1;
        if (self.thread == null) {
            self.thread = try std.Thread.spawn(.{ .stack_size = 1024 * 1024 }, Reconnector.run, .{self});
        }
    }
};

// A handshake failure is TRANSIENT if it stems from momentary resource
// pressure rather than a permanent misconfiguration. This classifier is
// consulted in exactly one place — newConnection's handshake loop — so
// "transient" is judged for a connection that has not yet carried any
// application traffic. That narrow scope is what makes the socket-level
// failures below safe to retry: mid-handshake there is no in-flight query to
// duplicate and no session state to lose, so a fresh attempt is always
// equivalent to the one that failed.
//
// Transient during a handshake:
//   * ConnectionRefused     — the listen backlog is full (the server is up,
//                             it just cannot enqueue another SYN right now).
//   * ConnectionTimedOut    — a slow SYN/ACK, or the server accepted and then
//                             never answered the startup packet before
//                             SO_RCVTIMEO fired.
//   * SocketTimedOut        — the SO_RCVTIMEO/SO_SNDTIMEO expiry itself: the
//                             server took the connection but is too saturated
//                             to finish the startup exchange in time.
//   * ConnectionResetByPeer — the server aborted a half-open connection. A
//                             backlog overflow, a postmaster recycling under
//                             load, or a connection proxy restarting all look
//                             like this; none of them are about us.
//   * BrokenPipe            — the same event observed while we were still
//                             writing the startup packet.
//   * EndOfStream / Closed  — the peer closed cleanly before answering. A
//                             rejection is never shaped like this: PostgreSQL
//                             sends an ErrorResponse first, which parses and
//                             surfaces as error.PG below.
//   * AddressInUse / AddressNotAvailable — ephemeral-port contention; ports
//                             recycle out of TIME_WAIT on their own.
//   * SocketCreateFailed    — fd/socket exhaustion, which drains as other
//                             work completes.
//   * Interrupted           — a signal landed before any byte moved, so the
//                             attempt never started; nothing was observed
//                             about the server at all.
//   * UnknownConnectError   — connect()'s catch-all; at connect time an
//                             unrecognised errno is overwhelmingly a
//                             resource-pressure variant, and the raw number
//                             is logged for the next occurrence.
//
// Permanent (NOT retried):
//   * error.PG              — the server answered. A rejected role, a wrong
//                             password, or a refused database is a decision,
//                             not a blip; retrying only delays the report.
//   * ReadFailed / WriteFailed — an UNMAPPED socket errno. Unlike connect's
//                             catch-all these are the fault-shaped ones
//                             (EFAULT/EINVAL); 64 retries would be pure waste,
//                             and the raw errno is printed so the case can be
//                             added deliberately.
//   * SocketClosed          — our own descriptor went away mid-handshake,
//                             which means shutdown is underway; reconnecting
//                             into a closing pool is not wanted.
//   * NotConnected, PermissionDenied, UnixSocketNotFound, DnsResolveFailed,
//     NetworkUnreachable, HostUnreachable, the SSL errors, protocol errors —
//     all describe a configuration or environment that will not change within
//     the retry budget.
/// The accounting from the last handshake this thread gave up on.
///
/// `newConnection` knows how many attempts it made, how long they took and what
/// deadline it was working to, but that knowledge died in a stderr line: the
/// error a caller receives names only the failure KIND. Recording it here lets
/// the Python-facing error say how hard the driver tried, which is the
/// difference between "the server refused instantly" and "the server never
/// answered and ate the whole budget" — opposite problems with the same error
/// name. Thread-local because a failure belongs to the caller that provoked it.
pub const HandshakeFailure = struct {
    attempts: u16 = 0,
    elapsed_ms: u64 = 0,
    budget_ms: u64 = 0,
    valid: bool = false,
};

threadlocal var last_handshake_failure: HandshakeFailure = .{};

fn recordHandshakeFailure(attempts: u16, elapsed_ms: u64, budget_ms: u64) void {
    last_handshake_failure = .{
        .attempts = attempts,
        .elapsed_ms = elapsed_ms,
        .budget_ms = budget_ms,
        .valid = true,
    };
}

/// Take the accounting recorded by the most recent failed handshake on this
/// thread, clearing it so a later unrelated error cannot inherit stale numbers.
pub fn takeHandshakeFailure() ?HandshakeFailure {
    if (!last_handshake_failure.valid) return null;
    const out = last_handshake_failure;
    last_handshake_failure = .{};
    return out;
}

/// What the SERVER said when it refused a handshake: its ErrorResponse's
/// SQLSTATE, message and detail ("database \"x\" does not exist", "password
/// authentication failed for user \"y\""). The error a caller receives for
/// such a refusal is only `error.PG`; the reason lived in the dying
/// connection and was printed to stderr, so every caller told an operator
/// less than PostgreSQL had. Copied out of the connection before it is torn
/// down — the text is the server's, already in memory, so the copy is
/// exactly its size — and owned by the record until taken. Thread-local for
/// the reason `HandshakeFailure` is.
pub const ServerRefusal = struct {
    allocator: Allocator,
    code: []u8,
    message: []u8,
    detail: []u8,

    pub fn deinit(self: ServerRefusal) void {
        self.allocator.free(self.code);
        self.allocator.free(self.message);
        self.allocator.free(self.detail);
    }
};

threadlocal var last_server_refusal: ?ServerRefusal = null;

fn recordServerRefusal(allocator: Allocator, pg_err: lib.proto.Error) void {
    if (last_server_refusal) |stale| stale.deinit();
    last_server_refusal = null;
    // An allocation failure here costs the operator the server's words, never
    // the error itself: the caller still gets `error.PG`.
    const code = allocator.dupe(u8, pg_err.code) catch return;
    const message = allocator.dupe(u8, pg_err.message) catch {
        allocator.free(code);
        return;
    };
    const detail = allocator.dupe(u8, pg_err.detail orelse "") catch {
        allocator.free(code);
        allocator.free(message);
        return;
    };
    last_server_refusal = .{
        .allocator = allocator,
        .code = code,
        .message = message,
        .detail = detail,
    };
}

/// Take the server's words from the most recent refused handshake on this
/// thread (the caller owns the record: `deinit` it). Null when no server
/// refused anything since the last take.
pub fn takeServerRefusal() ?ServerRefusal {
    const out = last_server_refusal;
    last_server_refusal = null;
    return out;
}

fn isTransientConnectError(err: anyerror) bool {
    return switch (err) {
        error.ConnectionRefused,
        error.ConnectionTimedOut,
        error.SocketTimedOut,
        error.ConnectionResetByPeer,
        error.BrokenPipe,
        error.EndOfStream,
        error.Closed, // the reader's name for a zero-length read mid-message
        error.Interrupted, // a signal landed before any byte moved
        error.AddressInUse,
        error.AddressNotAvailable, // ephemeral port exhaustion — ports recycle
        error.SocketCreateFailed,
        error.UnknownConnectError,
        => true,
        else => false,
    };
}

/// An attempt that ended because its wait ran out, not because anything
/// answered: the connect's poll or a read reached the attempt's deadline.
fn isDeadlineWait(err: anyerror) bool {
    return switch (err) {
        error.ConnectionTimedOut, error.SocketTimedOut => true,
        else => false,
    };
}

/// The error a connect that gives up reports. The final attempt's own error,
/// except when the overall budget ran out during a wait (`isDeadlineWait`)
/// after an earlier attempt SAW a failure: then that failure. A refused
/// loopback connect on a loaded CI runner took ~100 ms to be reported; the
/// attempt begun with ~130 ms left was cut by the deadline, and the connect
/// reported ConnectionTimedOut for a port that refused it four times in a
/// row. The least-attempt floor (CONNECT_MIN_ATTEMPT_NS) narrows that window
/// but is a guess at how fast a refusal arrives; this does not guess.
fn reportedConnectError(err: anyerror, out_of_budget: bool, seen: ?anyerror) anyerror {
    if (out_of_budget and isDeadlineWait(err)) {
        if (seen) |saw| return saw;
    }
    return err;
}

test "reportedConnectError: a deadline-cut last attempt reports what the earlier attempts saw" {
    const r = reportedConnectError;
    // Refused three times, the fourth cut by the budget: the refusal.
    try std.testing.expectEqual(error.ConnectionRefused, r(error.ConnectionTimedOut, true, error.ConnectionRefused));
    try std.testing.expectEqual(error.ConnectionRefused, r(error.SocketTimedOut, true, error.ConnectionRefused));
    // Nothing ever answered: the timeout is the truth.
    try std.testing.expectEqual(error.ConnectionTimedOut, r(error.ConnectionTimedOut, true, null));
    // A timeout well inside the budget is the attempt's own answer.
    try std.testing.expectEqual(error.ConnectionTimedOut, r(error.ConnectionTimedOut, false, error.ConnectionRefused));
    // A definite final error is reported as itself.
    try std.testing.expectEqual(error.ConnectionResetByPeer, r(error.ConnectionResetByPeer, true, error.ConnectionRefused));
    try std.testing.expect(isDeadlineWait(error.ConnectionTimedOut));
    try std.testing.expect(!isDeadlineWait(error.ConnectionRefused));
}

// Capped exponential backoff for transient connect failures, bounded by the
// caller's connect timeout as an OVERALL deadline. This makes the retry
// self-correcting by failure speed, not just count:
//   * A fast-failing transient error (ephemeral-port exhaustion returns
//     immediately) gets many retries within the budget, riding out a
//     connection storm as ports/queue slots free up.
//   * A slow failure (unreachable host that consumes the whole connect
//     timeout on the first attempt) leaves no budget for a retry, so it
//     fails fast — honoring the timeout the caller asked for.
// Permanent errors (auth, bad host type) are never retried (see
// isTransientConnectError). Per-attempt backoff is capped so one sleep never
// dominates the budget; a hard attempt cap backstops instant-fail spins.
const CONNECT_MAX_ATTEMPTS: u16 = 64;
const CONNECT_BACKOFF_BASE_NS: u64 = 25 * std.time.ns_per_ms;
const CONNECT_BACKOFF_CAP_NS: u64 = 500 * std.time.ns_per_ms;
// Retry budget when no connect timeout is configured (connect_timeout_ms == 0,
// i.e. OS-default blocking connect): enough to self-heal a transient storm
// without hanging a startup indefinitely.
const CONNECT_DEFAULT_BUDGET_NS: u64 = 5 * std.time.ns_per_s;
// The least time a retry is started with. An attempt begun with the last
// crumb of the budget cannot complete — a refused connect whose RST is not
// seen inside a 1 ms poll on a loaded host reads as ConnectionTimedOut — and
// its failure would then be reported instead of the error every attempt
// before it actually saw. So when the backoff would leave less than this, the
// loop gives up with the error it has.
const CONNECT_MIN_ATTEMPT_NS: u64 = 50 * std.time.ns_per_ms;

// One whole handshake: TCP connect (plus any TLS upgrade) followed by the
// startup/authentication exchange. The two halves are attempted together
// because a saturated server fails either of them for the same reason — its
// accept queue overflowed, it recycled the backend before authenticating — and
// because a connection that died partway through authentication is only
// recoverable by starting a new one. On failure the socket is torn down, so
// the caller may simply call this again.
//
// `remaining_ms` is what is left of the caller's overall deadline. Both halves
// are clamped to it so a LATER attempt cannot block for the full configured
// timeout all over again: without the clamp, a handshake that reached a server
// which then went silent would sit in SO_RCVTIMEO for the whole timeout on top
// of everything the earlier attempts already spent, and the pool would return
// long after the deadline the caller set.
//
// Clamping the per-read timeout is not enough on its own: SO_RCVTIMEO bounds
// one read() and every arriving byte re-arms it, and the exchange is several
// reads (the authentication request, a SASL round trip, then ParameterStatus,
// BackendKeyData and ReadyForQuery). A server that is slow at each step —
// under load a backend answers the startup packet only after its fork, and
// ReadyForQuery only after its relation cache is built — could take the full
// remainder at EACH read, so one attempt ran to several budgets, and a peer
// that trickled its messages kept the handshake alive with no end at all. The
// reader is therefore given the attempt's absolute deadline, and every read of
// the exchange is armed with what is left of it.
fn handshake(pool: *Pool, conn: *Conn, remaining_ms: u32, deadline_ns: i128) !void {
    const opts = &pool._opts;
    var auth_opts = opts.auth;
    if (auth_opts.timeout > 0) {
        auth_opts.timeout = @min(auth_opts.timeout, remaining_ms);
    }
    // Host selection, TLS negotiation and authentication, all under the one
    // deadline (Conn.connect); a reconnect goes through the same selection.
    conn.* = try Conn.connect(pool._allocator, opts.connect, auth_opts, pool.tlsSource(), deadline_ns, noteServerRefusal);
}

/// The server refused the session: noted once, on the attempt about to be
/// reported, and kept for the caller's error message.
///
/// The note on stderr carries the SQLSTATE and severity and NOTHING the server
/// said. The server echoes what it was sent -- a role or database name -- and
/// a malformed connection string can send a credential as one
/// (`?user=svc:secret`, `postgresql://host/svc:secret@host/db`); this line has
/// no connection string to redact against, and the raised error, which does,
/// carries the server's words through the redactor (`redactEchoedSecrets`).
fn noteServerRefusal(allocator: Allocator, pg_err: lib.proto.Error) void {
    lib.metrics.note("newConnection: the server refused the session ({s}, SQLSTATE {s}); the raised error carries its words, redacted", .{ pg_err.severity, pg_err.code });
    recordServerRefusal(allocator, pg_err);
}

/// Why a connect gave up, for `hyperdjango_db_connect_failures_total{reason}`.
fn connectFailureReason(err: anyerror) lib.metrics.ConnectFailure {
    if (Conn.isTlsFailure(err)) return .tls;
    if (Conn.isGssFailure(err)) return .gss;
    return switch (err) {
        error.DnsResolveFailed, error.DnsResolveTimedOut => .dns,
        error.ConnectionRefused => .refused,
        error.ConnectionTimedOut, error.SocketTimedOut => .timeout,
        error.PG => .server_refused,
        error.WrongSessionType => .not_target_session,
        else => .other,
    };
}

fn newConnection(pool: *Pool, log_failure: bool) !*Conn {
    const opts = &pool._opts;
    const allocator = pool._allocator;
    _ = log_failure;

    const conn = allocator.create(Conn) catch |err| {
        lib.metrics.note("newConnection: alloc FAILED err={s}", .{@errorName(err)});
        return err;
    };
    errdefer allocator.destroy(conn);

    // Run the handshake, retrying transient failures with backoff so a
    // connection storm (many pools/tests connecting at once) or a brief blip
    // doesn't fail pool init outright — bounded by the caller's connect
    // timeout as an overall deadline (see the constants above).
    const budget_ns: u64 = if (opts.connect.connect_timeout_ms > 0)
        @as(u64, opts.connect.connect_timeout_ms) * std.time.ns_per_ms
    else
        CONNECT_DEFAULT_BUDGET_NS;
    const start_ns = pg_compat.nanoTimestamp();
    // bounded: budget_ns is a u64 of nanoseconds; an i128 holds every u64.
    const deadline_ns = start_ns + @as(i128, @intCast(budget_ns));
    var attempt: u16 = 0;
    // The latest failure an attempt actually SAW (a refusal, a reset), as
    // opposed to a wait the overall deadline cut short. Reported in place of
    // a final attempt that only ran out of budget (`reportedConnectError`).
    var seen_err: ?anyerror = null;
    while (true) {
        // Never hand an attempt a zero timeout — in this driver zero means
        // "block forever", the opposite of what an exhausted budget wants.
        // bounded: @max with 0 makes this non-negative, and the difference of two
        // nanosecond stamps within one connect budget is far inside a u64.
        const left_ns: u64 = @intCast(@max(deadline_ns - pg_compat.nanoTimestamp(), 0));
        // bounded: left_ns is at most the connect budget, whose own ceiling is a
        // u32 of milliseconds before it is widened to nanoseconds above.
        const left_ms: u32 = @intCast(@max(left_ns / std.time.ns_per_ms, 1));
        if (handshake(pool, conn, left_ms, deadline_ns)) {
            break;
        } else |err| {
            attempt += 1;
            const now_ns = pg_compat.nanoTimestamp();
            const out_of_budget = now_ns >= deadline_ns;
            // Exponential backoff, capped. When it would leave less than the
            // least attempt window, there is no retry worth starting: give up
            // with this error rather than sleep into a doomed last attempt.
            const shift: u6 = @intCast(@min(attempt - 1, 20));
            const backoff = @min(CONNECT_BACKOFF_BASE_NS << shift, CONNECT_BACKOFF_CAP_NS);
            // bounded: @max with 0 makes this non-negative, and the remainder of a
            // connect budget is far inside a u64 of nanoseconds.
            const remaining_ns: u64 = @intCast(@max(deadline_ns - now_ns, 0));
            const no_room = remaining_ns <= backoff + CONNECT_MIN_ATTEMPT_NS;
            if (!isDeadlineWait(err)) seen_err = err;
            if (attempt >= CONNECT_MAX_ATTEMPTS or out_of_budget or no_room or !isTransientConnectError(err)) {
                const reported = reportedConnectError(err, out_of_budget, seen_err);
                // Elapsed time is the first thing worth knowing when a
                // handshake gives up: it separates "the server refused
                // instantly" from "the server never answered and ate the
                // whole budget", which need opposite responses.
                const elapsed_ms = @divTrunc(now_ns - start_ns, std.time.ns_per_ms);
                // bounded: elapsed_ms is now minus a stamp taken earlier in this
                // call, so it is non-negative; it is the budget plus at most the
                // last attempt's overshoot of its deadline (a poll woken late on
                // a loaded host), far inside the parameter's range.
                recordHandshakeFailure(attempt, @intCast(elapsed_ms), budget_ns / std.time.ns_per_ms);
                // No host, user or database here: each is a part of the
                // connection string, and a malformed one can carry a
                // credential in any of them. The raised error names the target
                // through the redactor; this line says what happened.
                lib.metrics.connectFailed(connectFailureReason(reported));
                lib.metrics.note(
                    "newConnection: handshake FAILED err={s} (after {d} attempt(s), {d}ms, budget {d}ms); the raised error names the target, redacted",
                    .{ @errorName(reported), attempt, elapsed_ms, budget_ns / std.time.ns_per_ms },
                );
                return reported;
            }
            // The room check above leaves at least the least attempt window
            // after this sleep, so it never overshoots the deadline.
            pg_compat.sleep(backoff);
        }
    }

    conn._pool = pool;
    var last: Pool.LastConnect = .{
        .opened = true,
        .host_index = conn._host_index,
        .tls = conn._stream.isTls(),
        .gss = conn._stream.isGss(),
    };
    const version = conn._stream.tlsVersion();
    const n = @min(version.len, last.tls_version.len);
    @memcpy(last.tls_version[0..n], version[0..n]);
    // bounded: n is at most the 16-byte buffer's length.
    last.tls_version_len = @intCast(n);
    pool._mutex.lock();
    pool._last = last;
    pool._mutex.unlock();
    return conn;
}

test "isTransientConnectError: a socket option failing on a reset connection is retried; a refused option is not" {
    // stream.setRcvTimeout names a setsockopt that failed because the peer
    // reset the connection ConnectionResetByPeer — the handshake rides it out.
    try std.testing.expect(isTransientConnectError(lib.stream.mapSockOptErrno(22, true)));
    try std.testing.expect(isTransientConnectError(lib.stream.mapSockOptErrno(54, false)));
    // A kernel that refused the option on a live socket, or a descriptor
    // closed under the caller, is not something a new attempt can change.
    try std.testing.expect(!isTransientConnectError(lib.stream.mapSockOptErrno(22, false)));
    try std.testing.expect(!isTransientConnectError(error.SetSockOpt));
    try std.testing.expect(!isTransientConnectError(error.SocketClosed));
}

const t = lib.testing;
test "Pool" {
    // Three threads share two connections at the pool's default acquire
    // timeout. A connection that comes back while a thread waits is handed to
    // the oldest waiter, so one thread's wait is bounded by the statement or
    // two queued ahead of it — never by the other threads' whole run, which
    // under a Debug build with the driver's trace lines on outlasts the
    // default ten seconds. All 1500 inserts land, and nobody times out.
    var pool = try Pool.init(t.allocator, .{
        .size = 2,
        .auth = t.authOpts(.{}),
        .connect_on_init_count = 1,
    });
    defer pool.deinit();

    {
        const c1 = try pool.acquire();
        const l1 = c1.lease();
        // unreachable: this scope is the checkout's only holder, so its lease is current.
        defer pool.release(c1, l1) catch unreachable;
        _ = try c1.exec(
            \\ drop table if exists pool_test;
            \\ create table pool_test (id int not null)
        , .{});
    }

    const t1 = try std.Thread.spawn(.{}, testPool, .{pool});
    const t2 = try std.Thread.spawn(.{}, testPool, .{pool});
    const t3 = try std.Thread.spawn(.{}, testPool, .{pool});

    t1.join();
    t2.join();
    t3.join();

    {
        const c1 = try pool.acquire();
        const l1 = c1.lease();
        // unreachable: this scope is the checkout's only holder, so its lease is current.
        defer c1.release(l1) catch unreachable;

        const affected = try c1.exec("delete from pool_test", .{});
        try t.expectEqual(1500, affected.?);
    }
    try t.expectEqual(0, pool.stats().timeout_count);
}

test "Pool: a released connection goes to the oldest waiter, not back to the thread that released it" {
    // One connection, held here while four threads queue for it one after
    // another. Releasing it and immediately asking again is exactly the move
    // that used to win: the releaser still ran and the waiter it signalled
    // had yet to be scheduled. Now the connection is handed to the oldest
    // waiter as it is released, the releaser joins the end of the queue, and
    // the turns are taken in arrival order with the releaser last.
    var pool = try Pool.init(t.allocator, .{
        .size = 1,
        .auth = t.authOpts(.{}),
        .timeout = 60_000,
    });
    defer pool.deinit();

    const waiter_count = 4;
    const Turns = struct {
        taken: std.atomic.Value(usize) = .init(0),
        // rank[k] = arrival rank of whoever took the k-th turn.
        rank: [waiter_count + 1]usize = @splat(std.math.maxInt(usize)),

        fn take(self: *@This(), rank: usize) void {
            const turn = self.taken.fetchAdd(1, .acq_rel);
            self.rank[turn] = rank;
        }
    };
    const Queued = struct {
        fn run(p: *Pool, turns: *Turns, rank: usize, out: *?anyerror) void {
            if (p.acquire()) |conn| {
                const lease = conn.lease();
                turns.take(rank);
                out.* = null;
                p.release(conn, lease) catch |err| {
                    out.* = err;
                };
            } else |err| {
                out.* = err;
            }
        }
    };

    var turns: Turns = .{};
    var outcomes: [waiter_count]?anyerror = @splat(error.NeverRan);
    var threads: [waiter_count]std.Thread = undefined;

    const held = try pool.acquire();
    for (0..waiter_count) |i| {
        threads[i] = try std.Thread.spawn(.{}, Queued.run, .{ pool, &turns, i, &outcomes[i] });
        // Each thread is queued before the next one starts, so arrival order
        // is spawn order; up to ten seconds for a thread to get there.
        var polls: usize = 0;
        while (pool.stats().waiters != i + 1 and polls < 10_000) : (polls += 1) pg_compat.sleep(std.time.ns_per_ms);
        try t.expectEqual(i + 1, pool.stats().waiters);
    }

    try pool.release(held, held.lease());
    const again = try pool.acquire();
    turns.take(waiter_count);
    try pool.release(again, again.lease());

    for (threads) |thread| thread.join();
    for (outcomes) |outcome| try t.expectEqual(null, outcome);
    for (turns.rank, 0..) |rank, turn| try t.expectEqual(turn, rank);
    const s = pool.stats();
    try t.expectEqual(0, s.waiters);
    try t.expectEqual(0, s.timeout_count);
}

test "Pool: a release under a spent lease is refused by name and leaves the new holder's connection alone" {
    // One connection, held here while a waiter queues for it. Releasing it
    // hands it straight to the waiter under a lease of the waiter's own. A
    // second release by this (former) holder carries the spent token: it used
    // to be accepted — the connection was not resident, so nothing marked it
    // as already returned — and put the waiter's connection back in the
    // free-list while the waiter was using it. Now it is refused with
    // error.StaleLease and touches nothing: the waiter still holds the
    // connection, runs a statement on it and gives it back under its own
    // lease; the free-list never holds it twice.
    var pool = try Pool.init(t.allocator, .{
        .size = 1,
        .auth = t.authOpts(.{}),
        .timeout = 60_000,
    });
    defer pool.deinit();

    const Handoff = struct {
        conn: std.atomic.Value(?*Conn) = .init(null),
        lease: std.atomic.Value(u64) = .init(0),
        go: std.atomic.Value(bool) = .init(false),
        out: ?anyerror = error.NeverRan,

        fn run(self: *@This(), p: *Pool) void {
            const conn = p.acquire() catch |err| {
                self.out = err;
                return;
            };
            self.lease.store(conn.lease(), .release);
            self.conn.store(conn, .release);
            var polls: usize = 0;
            while (!self.go.load(.acquire) and polls < 10_000) : (polls += 1) pg_compat.sleep(std.time.ns_per_ms);
            const one = conn.exec("select 1", .{}) catch |err| {
                self.out = err;
                return;
            };
            if (one == null) {
                self.out = error.NoRowCount;
                return;
            }
            p.release(conn, self.lease.load(.acquire)) catch |err| {
                self.out = err;
                return;
            };
            self.out = null;
        }
    };

    const held = try pool.acquire();
    const spent = held.lease();
    try t.expectEqual(1, spent & 1); // a checkout token is odd

    var handoff: Handoff = .{};
    const waiter = try std.Thread.spawn(.{}, Handoff.run, .{ &handoff, pool });
    var polls: usize = 0;
    while (pool.stats().waiters != 1 and polls < 10_000) : (polls += 1) pg_compat.sleep(std.time.ns_per_ms);
    try t.expectEqual(1, pool.stats().waiters);

    try pool.release(held, spent); // handed to the waiter
    polls = 0;
    while (handoff.conn.load(.acquire) == null and polls < 10_000) : (polls += 1) pg_compat.sleep(std.time.ns_per_ms);
    const theirs = handoff.conn.load(.acquire).?;
    const their_lease = handoff.lease.load(.acquire);
    try t.expectEqual(held, theirs);
    try t.expectEqual(spent + 2, their_lease); // the next checkout of the same connection

    // The duplicate release after the hand-off, and a token no checkout is
    // ever given (even), are both refused and change nothing.
    try t.expectError(error.StaleLease, pool.release(held, spent));
    try t.expectError(error.StaleLease, pool.release(held, spent + 1));
    {
        const s = pool.stats();
        try t.expectEqual(0, s.available);
        try t.expectEqual(1, s.in_use);
        try t.expectEqual(2, s.stale_release_count);
        try t.expectEqual(their_lease, theirs.lease());
    }

    handoff.go.store(true, .release);
    waiter.join();
    try t.expectEqual(null, handoff.out);

    // Back in the free-list exactly once; a release under the waiter's own
    // (now spent) lease is a duplicate like any other.
    try t.expectError(error.StaleLease, pool.release(theirs, their_lease));
    const s = pool.stats();
    try t.expectEqual(1, s.available);
    try t.expectEqual(0, s.in_use);
    try t.expectEqual(3, s.stale_release_count);
    try t.expectEqual(0, s.timeout_count);
}

test "Pool: a busy pool serves every waiter inside a timeout far shorter than the run" {
    // Eight threads share two connections, each holding one for a fixed time
    // a dozen times over: at most two holds run at once, so the run lasts at
    // least 8 * 12 * 30 / 2 = 1440 ms, well past the 900 ms acquire timeout.
    // A waiter has at most six others ahead of it, three holds' worth, so
    // with the queue handing each returned connection to the oldest waiter
    // nobody comes near the timeout. Without it, a thread that released and
    // asked again could keep taking the connection back, and a waiter that
    // lost every race timed out on a pool that was busy the whole time.
    const thread_count = 8;
    const rounds = 12;
    const hold_ns = 30 * std.time.ns_per_ms;
    const timeout_ms = 900;
    var pool = try Pool.init(t.allocator, .{
        .size = 2,
        .auth = t.authOpts(.{}),
        .connect_on_init_count = 2,
        .timeout = timeout_ms,
    });
    defer pool.deinit();

    const Worker = struct {
        fn run(p: *Pool, out: *?anyerror) void {
            for (0..rounds) |_| {
                const conn = p.acquire() catch |err| {
                    out.* = err;
                    return;
                };
                const lease = conn.lease();
                pg_compat.sleep(hold_ns);
                p.release(conn, lease) catch |err| {
                    out.* = err;
                    return;
                };
            }
            out.* = null;
        }
    };

    var outcomes: [thread_count]?anyerror = @splat(error.NeverRan);
    var threads: [thread_count]std.Thread = undefined;
    const started = pg_compat.nanoTimestamp();
    for (&threads, &outcomes) |*thread, *outcome| {
        thread.* = try std.Thread.spawn(.{}, Worker.run, .{ pool, outcome });
    }
    for (threads) |thread| thread.join();
    const elapsed_ns = pg_compat.nanoTimestamp() - started;

    for (outcomes) |outcome| try t.expectEqual(null, outcome);
    const s = pool.stats();
    try t.expectEqual(0, s.timeout_count);
    try t.expectEqual(thread_count * rounds, s.acquire_count);
    try t.expectEqual(0, s.waiters);
    // The run really did outlast one acquire timeout: the bound above is
    // what the queue gives, not a run too short to test it.
    try t.expectEqual(true, elapsed_ns >= timeout_ms * std.time.ns_per_ms);
}

test "Pool: Release" {
    var pool = try Pool.init(t.allocator, .{
        .size = 2,
        .auth = t.authOpts(.{}),
    });
    defer pool.deinit();

    const c1 = try pool.acquire();
    const l1 = c1.lease();
    c1._state = .query;
    try pool.release(c1, l1);
}

test "Pool: stats" {
    var pool = try Pool.init(t.allocator, .{
        .size = 3,
        .auth = t.authOpts(.{}),
        // Pre-warm the whole pool so this test sees a fixed starting shape;
        // the on-demand growth path has its own test below.
        .connect_on_init_count = 3,
    });
    defer pool.deinit();

    // Initial state: all connections available
    {
        const s = pool.stats();
        try t.expectEqual(3, s.size);
        try t.expectEqual(3, s.available);
        try t.expectEqual(0, s.missing);
        try t.expectEqual(0, s.in_use);
    }

    // Acquire one connection
    const c1 = try pool.acquire();
    {
        const s = pool.stats();
        try t.expectEqual(3, s.size);
        try t.expectEqual(2, s.available);
        try t.expectEqual(0, s.missing);
        try t.expectEqual(1, s.in_use);
    }

    // Acquire another
    const c2 = try pool.acquire();
    {
        const s = pool.stats();
        try t.expectEqual(3, s.size);
        try t.expectEqual(1, s.available);
        try t.expectEqual(0, s.missing);
        try t.expectEqual(2, s.in_use);
    }

    // Release one
    try pool.release(c1, c1.lease());
    {
        const s = pool.stats();
        try t.expectEqual(3, s.size);
        try t.expectEqual(2, s.available);
        try t.expectEqual(0, s.missing);
        try t.expectEqual(1, s.in_use);
    }

    // Release the other
    try pool.release(c2, c2.lease());
    {
        const s = pool.stats();
        try t.expectEqual(3, s.size);
        try t.expectEqual(3, s.available);
        try t.expectEqual(0, s.missing);
        try t.expectEqual(0, s.in_use);
    }
}

test "Pool: init opens only the eager count, acquire grows the rest" {
    var pool = try Pool.init(t.allocator, .{
        .size = 4,
        .auth = t.authOpts(.{}),
        .connect_on_init_count = 1,
    });
    defer pool.deinit();

    // One connection exists; the other three slots are empty but owned.
    {
        const s = pool.stats();
        try t.expectEqual(4, s.size);
        try t.expectEqual(1, s.available);
        try t.expectEqual(3, s.missing);
        try t.expectEqual(0, s.in_use);
    }

    // The first acquire takes the resident connection — no growth needed.
    const c1 = try pool.acquire();
    {
        const s = pool.stats();
        try t.expectEqual(0, s.available);
        try t.expectEqual(3, s.missing);
        try t.expectEqual(1, s.in_use);
    }

    // The free-list is empty, so this acquire fills an empty slot for itself
    // rather than waiting. `missing` drops, `in_use` rises, capacity is
    // unchanged — growth never exceeds `size`.
    const c2 = try pool.acquire();
    {
        const s = pool.stats();
        try t.expectEqual(0, s.available);
        try t.expectEqual(2, s.missing);
        try t.expectEqual(2, s.in_use);
    }

    // A grown connection is a full member of the pool: it works, and it goes
    // back on the free-list like any other.
    _ = try c2.exec("select 1", .{});
    try pool.release(c2, c2.lease());
    {
        const s = pool.stats();
        try t.expectEqual(1, s.available);
        try t.expectEqual(2, s.missing);
        try t.expectEqual(1, s.in_use);
    }

    try pool.release(c1, c1.lease());
    const s = pool.stats();
    try t.expectEqual(2, s.available);
    try t.expectEqual(2, s.missing);
    try t.expectEqual(0, s.in_use);
    // The two slots nobody ever needed were never opened.
    try t.expectEqual(2, s.acquire_count);
}

test "Pool: growth stops at size and then waits" {
    var pool = try Pool.init(t.allocator, .{
        .size = 2,
        .auth = t.authOpts(.{}),
        .connect_on_init_count = 1,
        .timeout = 50, // ms — we WANT the third acquire to give up quickly
    });
    defer pool.deinit();

    const c1 = try pool.acquire(); // resident
    const c2 = try pool.acquire(); // grown on demand

    // Both slots are now filled and checked out. A third acquire has nothing
    // to take and nothing left to grow into, so it waits for a release and
    // reports Timeout — it must NOT open a connection beyond `size`.
    try t.expectError(error.Timeout, pool.acquire());
    {
        const s = pool.stats();
        try t.expectEqual(2, s.size);
        try t.expectEqual(0, s.available);
        try t.expectEqual(0, s.missing);
        try t.expectEqual(2, s.in_use);
        try t.expectEqual(1, s.timeout_count);
        // The waiter was accounted for on the way in AND on the way out.
        try t.expectEqual(0, s.waiters);
        try t.expectEqual(1, s.max_waiters);
    }

    try pool.release(c1, c1.lease());
    try pool.release(c2, c2.lease());
}

test "Pool: closing wakes a parked waiter, which leaves with PoolClosed" {
    // The acquire timeout is a minute: a waiter that came back with Timeout
    // slept it out, which is what a close used to cost every waiter.
    var pool = try Pool.init(t.allocator, .{
        .size = 1,
        .auth = t.authOpts(.{}),
        .timeout = 60_000,
    });
    defer pool.deinit();

    const held = try pool.acquire();

    const Waiter = struct {
        fn run(p: *Pool, out: *?anyerror) void {
            if (p.acquire()) |conn| {
                p.release(conn, conn.lease()) catch |err| {
                    out.* = err;
                    return;
                };
                out.* = null;
            } else |err| {
                out.* = err;
            }
        }
    };
    var outcome: ?anyerror = null;
    const waiter = try std.Thread.spawn(.{}, Waiter.run, .{ pool, &outcome });

    // The waiter is parked once the pool counts it; up to ten seconds for the
    // thread to get there.
    var polls: usize = 0;
    while (pool.stats().waiters == 0 and polls < 10_000) : (polls += 1) pg_compat.sleep(std.time.ns_per_ms);
    try t.expectEqual(1, pool.stats().waiters);

    pool.markClosing();
    waiter.join();

    try t.expectEqual(error.PoolClosed, outcome.?);
    const s = pool.stats();
    try t.expectEqual(0, s.waiters);
    try t.expectEqual(1, s.closed_count);
    try t.expectEqual(0, s.timeout_count);
    // An acquire that starts after the close is refused without waiting.
    try t.expectError(error.PoolClosed, pool.acquire());

    try pool.release(held, held.lease());
}

test "Pool: a parked waiter made hopeless is woken and refused, not timed out" {
    // The acquire timeout is a minute: a waiter that came back with Timeout
    // slept it out, which is what a waiter whose wait became hopeless while
    // it waited used to cost.
    var pool = try Pool.init(t.allocator, .{
        .size = 1,
        .auth = t.authOpts(.{}),
        .timeout = 60_000,
    });
    defer pool.deinit();

    const held = try pool.acquire();

    const Gate = struct {
        lost: std.atomic.Value(bool) = .init(false),
        fn hopeless(self: *const @This(), _: usize) bool {
            return self.lost.load(.acquire);
        }
    };
    var gate: Gate = .{};
    const Waiter = struct {
        fn run(p: *Pool, g: *const Gate, out: *?anyerror) void {
            if (p.acquireUnless(g, Gate.hopeless)) |conn| {
                p.release(conn, conn.lease()) catch |err| {
                    out.* = err;
                    return;
                };
                out.* = null;
            } else |err| {
                out.* = err;
            }
        }
    };
    var outcome: ?anyerror = null;
    const waiter = try std.Thread.spawn(.{}, Waiter.run, .{ pool, &gate, &outcome });

    var polls: usize = 0;
    while (pool.stats().waiters == 0 and polls < 10_000) : (polls += 1) pg_compat.sleep(std.time.ns_per_ms);
    try t.expectEqual(1, pool.stats().waiters);

    // The held connection is taken out of circulation for good; whoever did
    // that wakes the waiters so each asks again.
    gate.lost.store(true, .release);
    pool.wakeWaiters();
    waiter.join();

    try t.expectEqual(error.PoolUndersized, outcome.?);
    const s = pool.stats();
    try t.expectEqual(0, s.waiters);
    try t.expectEqual(0, s.timeout_count);
    // An acquire that starts hopeless is refused without waiting.
    try t.expectError(error.PoolUndersized, pool.acquireUnless(@as(*const Gate, &gate), Gate.hopeless));

    try pool.release(held, held.lease());
}

test "Pool: eager count is clamped to [1, size]" {
    // 0 would leave the pool unable to prove the credentials at init; a value
    // above `size` has no slot to live in.
    var small = try Pool.init(t.allocator, .{
        .size = 2,
        .auth = t.authOpts(.{}),
        .connect_on_init_count = 0,
    });
    defer small.deinit();
    try t.expectEqual(1, small.stats().available);

    var big = try Pool.init(t.allocator, .{
        .size = 2,
        .auth = t.authOpts(.{}),
        .connect_on_init_count = 99,
    });
    defer big.deinit();
    const s = big.stats();
    try t.expectEqual(2, s.available);
    try t.expectEqual(0, s.missing);
}

test "Pool: exec" {
    var pool = try Pool.init(t.allocator, .{ .size = 1, .auth = t.authOpts(.{}) });
    defer pool.deinit();

    {
        const n = try pool.exec("insert into simple_table values ($1), ($2), ($3)", .{ "pool_insert_args_a", "pool_insert_args_b", "pool_insert_args_c" });
        try t.expectEqual(3, n.?);
    }

    {
        // this makes sure the connection was returned to the pool
        const n = try pool.exec("insert into simple_table values ($1)", .{"pool_insert_args_a"});
        try t.expectEqual(1, n.?);
    }
}

test "Pool: Query/Row" {
    var pool = try Pool.init(t.allocator, .{ .size = 1, .auth = t.authOpts(.{}) });
    defer pool.deinit();

    {
        _ = try pool.exec("insert into all_types (id, col_int8, col_text) values ($1, $2, $3)", .{ 100, 1, "val-1" });
        _ = try pool.exec("insert into all_types (id, col_int8, col_text) values ($1, $2, $3)", .{ 101, 2, "val-2" });
    }

    for (0..3) |_| {
        var result = try pool.query("select col_int8, col_text from all_types where id = any($1)", .{[2]i32{ 100, 101 }});
        defer result.deinit();

        const row1 = (try result.nextUnsafe()) orelse unreachable;
        try t.expectEqual(1, row1.get(i64, 0));
        try t.expectString("val-1", row1.get([]u8, 1));

        const row2 = (try result.nextUnsafe()) orelse unreachable;
        try t.expectEqual(2, row2.get(i64, 0));
        try t.expectString("val-2", row2.get([]u8, 1));

        try t.expectEqual(null, result.nextUnsafe());
    }

    for (0..3) |_| {
        var row = try pool.rowUnsafe("select col_int8, col_text from all_types where id = $1", .{101}) orelse unreachable;
        defer row.deinit() catch {};

        try t.expectEqual(2, row.get(i64, 0));
        try t.expectString("val-2", row.get([]u8, 1));
    }
}

test "Pool: Row error" {
    var pool = try Pool.init(t.allocator, .{ .size = 1, .auth = t.authOpts(.{}) });
    defer pool.deinit();

    _ = try pool.rowUnsafe("insert into all_types (id) values ($1)", .{200});

    // This would segfault:
    // https://github.com/karlseguin/pg.zig/issues/34
    try t.expectError(error.PG, pool.rowUnsafe("insert into all_types (id) values ($1)", .{200}));

    try t.expectEqual(1, pool._available);
}

fn testPool(p: *Pool) void {
    for (0..500) |i| {
        // unreachable: test scaffolding against a fixture this file just created. Nothing
        // outside the process reaches it, and stopping on a broken fixture is what a test
        // harness is for.
        const conn = p.acquire() catch unreachable;
        const lease = conn.lease();
        // unreachable: test scaffolding against a fixture this file just created. Nothing
        // outside the process reaches it, and stopping on a broken fixture is what a test
        // harness is for.
        _ = conn.exec("insert into pool_test (id) values ($1)", .{i}) catch unreachable;
        // unreachable: this loop is the checkout's only holder, so its lease is current.
        conn.release(lease) catch unreachable;
    }
}
