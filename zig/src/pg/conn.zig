const std = @import("std");
const repeat = @import("repeat").repeat;
const lib = @import("lib.zig");
const Buffer = @import("buffer").Buffer;

const proto = lib.proto;
const types = lib.types;
const Pool = lib.Pool;
const Stmt = lib.Stmt;
const TlsSource = lib.tls.Source;
const Reader = lib.Reader;
const Result = lib.Result;
const Stream = lib.Stream;
const Timeout = lib.Timeout;
const QueryRow = lib.QueryRow;
const QueryRowUnsafe = lib.QueryRowUnsafe;

const os = std.os;
const Allocator = std.mem.Allocator;
const ArenaAllocator = std.heap.ArenaAllocator;

const TRACE = @import("builtin").optimize == .debug;
fn trace(comptime fmt: []const u8, args: anytype) void {
    if (TRACE) std.debug.print("[PG.CONN] " ++ fmt ++ "\n", args);
}

const DEFAULT_HOST = "127.0.0.1";
const DEFAULT_PORT: u16 = 5432;
/// A connect with no budget of its own (`open`, `openAndAuth`) gets this one.
pub const DEFAULT_CONNECT_BUDGET_MS: u32 = 10_000;
/// Most hosts one target may name. libpq has no limit; a connect tries them in
/// sequence under one deadline, so a list past this is a configuration that
/// cannot be served.
pub const MAX_HOSTS: usize = 64;

/// One host of a target: a TCP host (or a Unix-domain socket directory,
/// beginning with `/`) and its port.
pub const Host = struct {
    /// The host NAME: what TLS verifies and sends as SNI, and the password
    /// file's key. Empty when the target gave only a `hostaddr`.
    host: []const u8,
    port: u16 = DEFAULT_PORT,
    /// `hostaddr`: the numeric address the connection goes to, never looked
    /// up; null when `host` is resolved (or is a socket directory).
    hostaddr: ?[]const u8 = null,
    /// What the password file holds for this host, used only when the target
    /// names no password itself (libpq's precedence).
    passfile_password: ?[]const u8 = null,
};

/// `target_session_attrs`, libpq's meaning.
pub const SessionAttrs = enum {
    any,
    read_write,
    read_only,
    primary,
    standby,
    prefer_standby,

    pub fn parse(spelling: []const u8) ?SessionAttrs {
        inline for (.{ .{ "any", .any }, .{ "read-write", .read_write }, .{ "read-only", .read_only }, .{ "primary", .primary }, .{ "standby", .standby }, .{ "prefer-standby", .prefer_standby } }) |pair| {
            if (std.mem.eql(u8, spelling, pair[0])) return pair[1];
        }
        return null;
    }
};

/// `load_balance_hosts`, libpq's meaning.
pub const LoadBalance = enum { disable, random };

extern "c" fn getentropy(buf: [*]u8, len: usize) c_int;

/// Fisher-Yates over `order`, from fresh entropy (an unpredictable spread is
/// the point of `load_balance_hosts=random`; a failed entropy read leaves the
/// order as given).
fn shuffle(order: []u8) void {
    // bounded: one random byte per entry; order is at most MAX_HOSTS long.
    var noise: [MAX_HOSTS]u8 = undefined;
    if (getentropy(&noise, order.len) != 0) return;
    var i: usize = order.len;
    while (i > 1) {
        i -= 1;
        const j = @as(usize, noise[i]) % (i + 1);
        std.mem.swap(u8, &order[i], &order[j]);
    }
}

/// What each host of the last connect on this thread answered, in the order
/// tried -- the per-host report a failover list's failure carries ("db1:5432
/// ConnectionRefused; db2:5432 not read-write"), as libpq reports one outcome
/// per host. Thread-local: a failure belongs to the caller that provoked it.
/// Cleared at the start of every `Conn.connect`.
pub const HostOutcomes = struct {
    /// The most hosts reported; a longer list's tail is counted, not named.
    pub const MAX = 8;
    /// The longest host label kept.
    pub const LABEL_BYTES = 96;

    pub const Entry = struct {
        label_len: u8 = 0,
        // bounded: LABEL_BYTES (96); record() copies at most that much of a host.
        label: [LABEL_BYTES]u8 = undefined,
        port: u16 = 0,
        unix: bool = false,
        err: anyerror = error.ConnectionTimedOut,
        want: SessionAttrs = .any,

        pub fn host(self: *const Entry) []const u8 {
            return self.label[0..self.label_len];
        }
    };

    count: usize = 0,
    // bounded: MAX (8) entries; record() counts hosts past it without storing them.
    entries: [MAX]Entry = undefined,

    fn record(self: *HostOutcomes, h: Host, want: SessionAttrs, err: anyerror) void {
        defer self.count += 1;
        if (self.count >= MAX) return;
        var entry: Entry = .{ .port = h.port, .err = err, .want = want };
        const name = if (h.host.len > 0) h.host else (h.hostaddr orelse "");
        const n = @min(name.len, LABEL_BYTES);
        // bounded: n is at most LABEL_BYTES, the label's length.
        @memcpy(entry.label[0..n], name[0..n]);
        // bounded: n is at most LABEL_BYTES (96).
        entry.label_len = @intCast(n);
        entry.unix = name.len > 0 and name[0] == '/';
        self.entries[self.count] = entry;
    }

    /// The reported entries (at most MAX).
    pub fn reported(self: *const HostOutcomes) []const Entry {
        return self.entries[0..@min(self.count, MAX)];
    }
};

threadlocal var host_outcomes: HostOutcomes = .{};

/// The per-host outcomes of the last connect on this thread when it tried
/// more than one host and failed; null otherwise. Clears them.
pub fn takeHostOutcomes() ?HostOutcomes {
    const out = host_outcomes;
    host_outcomes = .{};
    if (out.count < 2) return null;
    return out;
}

pub const Conn = struct {
    // The TLS context source this connection owns, when it was opened
    // directly (`open`, `openAndAuth`) and NOT through a pool or a listener,
    // whose connections share the owner's source: freed with the connection.
    _tls_source: ?*TlsSource,

    // If we get a postgreSQL error, this will be set.
    err: ?proto.Error,

    // The underlying data for err
    _err_data: ?[]const u8,

    _stream: Stream,

    _pool: ?*Pool = null,

    // Which of the target's hosts this connection reached (an index into
    // `Opts.hosts`; 0 for a single-host target): what `pool_stats` reports.
    _host_index: u8 = 0,

    // Track connection age for pool rotation
    _query_count: u64 = 0,
    _created_at: i64 = 0,

    // Set by a holder that found the server had ended this session while it
    // sat idle (`Stream.idleHasSpoken`), so the pool's release replaces it
    // and counts why, instead of trying to reset a dead session first.
    _server_closed: bool = false,

    // Whether a transaction block was open on this session when the server
    // last said where it stood: the last ReadyForQuery's status byte was 'T'
    // (in a block) or 'E' (in a failed block). Unlike `_state`, a wire failure
    // does not overwrite it, so a connection that failed or was ended by the
    // server still says whether it took a transaction block with it -- the
    // fact that decides whether its replacement may run the next statement
    // (db.zig `blockLostOn`).
    _in_block: bool = false,

    // Whether the server began running the last extended-protocol statement:
    // false from the moment its Parse (`Stmt.prepare`) or its Bind
    // (`Stmt.execute`) goes out, true once the Bind is answered BindComplete
    // and the Execute behind it runs. A statement that failed with this false
    // never ran -- the server refused its Parse or Bind and skipped every
    // message up to the Sync -- so sending it again cannot repeat anything it
    // did (db.zig `retriesWithFreshParse`).
    _bind_completed: bool = false,

    // What a CancelRequest for this session needs (`cancel.zig`): the
    // BackendKeyData key, the address the socket is connected to, and -- for
    // an encrypted session -- the TLS source and the name it verified. Filled
    // at connect, read (copied) when a cancellable statement starts.
    _cancel: lib.cancel.Target = .{},

    // The current transation state, this is whatever the last ReadyForQuery
    // message told us
    _state: State,

    // A buffer used for writing to PG. This can grow dynamically as needed.
    _buf: Buffer,

    // Used to read data from PG. Has its own buffer which can grow dynamically
    _reader: Reader,

    _allocator: Allocator,

    // Holds information describing the query that we're executing. If the query
    // returns more columns than an appropriately sized ResultState is created as
    // needed.
    _result_state: Result.State,

    // Holds information describing the parameters that PG is expecting. If the
    // query has more parameters, than an appropriately sized one is created.
    // This is separate from _result_state because:
    //   (a) they are populated separately
    //   (b) have distinct lifetimes
    //   (c) they likely have different lengths;
    _param_oids: []i32,

    // cache_name => data necessary to re-execute previously prepared statement.
    // Bounded: when cache exceeds _stmt_cache_max, LRU entry is evicted.
    _prepared_statements: std.StringHashMapUnmanaged(Stmt.Describe),
    _stmt_cache_order: std.ArrayList([]const u8),
    _stmt_cache_max: usize,

    // Names of prepared statements evicted from local cache that need to be
    // deallocated on the PostgreSQL server. Drained during the next prepare()
    // by prepending Close messages to the PARSE batch — zero extra round-trips.
    _pending_deallocates: std.ArrayList([]const u8),

    // Set when the server reports a new client_encoding (a ParameterStatus
    // message, sent after SET/RESET client_encoding completes). The cached
    // statements' column names were decoded from RowDescriptions sent in the
    // OLD encoding, and a cache hit never reads a RowDescription again, so
    // they are dropped before the next statement looks one up. Not done in
    // `read` itself: the message arrives while the statement that changed the
    // encoding — itself possibly a cached one — is still being read.
    _client_encoding_changed: bool = false,

    // The session's client_encoding, as the server last reported it. The
    // server reports it at startup and after every change, so this follows
    // the session. Text a result carries is in this encoding: a renderer that
    // copies text bytes into a UTF-8 document (the JSON paths) must validate
    // them when it is not UTF8, and one that walks text for ASCII characters
    // (the tsquery renderer) must step by characters in the encodings where an
    // ASCII byte can be part of a longer one.
    _client_encoding: types.ClientEncoding = .utf8,

    // Checkout lease. EVEN while the connection is not checked out (resident
    // in its pool's free-list, or not yet handed to anyone); ODD while a
    // holder has it, the odd value being that holder's lease token. The pool
    // bumps it even -> odd when it hands the connection out (from the
    // free-list, to a queued waiter, or freshly connected) and a release
    // bumps it odd -> even by CAS from the token the holder was given — so
    // exactly one release per checkout is accepted, and a release carrying
    // any other token (a duplicate, or a stale holder's release after the
    // connection was handed on to someone else) is refused by name without
    // touching the connection. Several cleanup paths (the async-cancellation
    // orphan release, the transaction finally-block, thread-owned release at
    // pool close, pinned release) can each reach a release of the same
    // connection under the wrong interleaving; without the token, a second
    // release after a hand-off put the new holder's connection back in the
    // free-list while it was in use. Atomic because those paths run on
    // different threads under the no-GIL runtime.
    _lease: std.atomic.Value(u64) = std.atomic.Value(u64).init(0),

    const State = enum {
        idle,

        // something bad happened
        fail,

        // we're doing a query
        query,

        // we're in a transaction
        transaction,

        // PostgreSQL aborted the transaction after a statement error. The caller owns
        // recovery (ROLLBACK or ROLLBACK TO SAVEPOINT); the wire is still synchronized.
        transaction_failed,
    };

    pub const Opts = struct {
        /// One host, when `hosts` is empty (the driver's own tests).
        host: ?[]const u8 = null,
        port: ?u16 = null,
        /// Every host of the target, tried in order (shuffled under
        /// `load_balance_hosts = .random`); see `connect`.
        hosts: []const Host = &.{},
        write_buffer: ?u16 = null,
        read_buffer: ?u16 = null,
        result_state_size: u16 = 32,
        tls: lib.tls.Config = .{},
        /// `gssencmode`, `krbsrvname`, `gssdelegation` (`gss.zig`).
        gss: lib.gss.Config = .{},
        target_session_attrs: SessionAttrs = .any,
        load_balance_hosts: LoadBalance = .disable,
        connect_timeout_ms: u32 = 0, // `open`'s budget; 0 = DEFAULT_CONNECT_BUDGET_MS
    };

    pub const AuthOpts = struct {
        username: []const u8 = "postgres",
        password: ?[]const u8 = null,
        database: ?[]const u8 = null,
        timeout: u32 = 10_000,
        application_name: ?[]const u8 = null,
        startup_parameters: ?std.StringHashMap([]const u8) = null,
        /// SCRAM channel binding (`channel_binding`): `prefer` binds the
        /// exchange to the TLS session when the server offers
        /// SCRAM-SHA-256-PLUS on an encrypted connection, `require` refuses any
        /// authentication that is not so bound.
        channel_binding: lib.tls.ChannelBinding = .prefer,
        /// GSSAPI authentication's service name and delegation (`krbsrvname`,
        /// `gssdelegation`); `connect` copies them from `Opts.gss`.
        gss: lib.gss.Config = .{},
        /// The host the server's principal is named by (`krbsrvname@host`):
        /// the connection's host name, or its address when it gave none. Set
        /// per host by `connect`.
        gss_host: []const u8 = "",
        /// The connect's deadline, which bounds the GSSAPI library's calls; 0:
        /// `timeout` from the start of authentication.
        deadline_ns: i128 = 0,
    };

    pub const QueryOpts = struct {
        timeout: ?u32 = null,
        column_names: bool = lib.default_column_names,

        allocator: ?Allocator = null,
        // When set, result.deinit() (and every error exit of the query) gives
        // the connection back to the pool under this lease — the token the
        // caller was handed with the connection (`Conn.lease()` read right
        // after the acquire). Meant to be used internally by pool.query() and
        // the other pool utility wrappers, but applications might find it
        // useful to use in their own helpers.
        release_lease: ?u64 = null,

        // When not null, the prepared statement will be cached and re-used
        // by subsequent queries using the same name.
        cache_name: ?[]const u8 = null,

        // Optional inferred parameter type OIDs, declared in the Parse
        // message (one per $N placeholder, in order). When null, Parse
        // declares zero param types and PostgreSQL infers them from context
        // (the historical behavior). Supplying concrete OIDs is required for
        // shapes where context inference resolves the WRONG type — most
        // notably `col = ANY(ARRAY[$1,$2,...])`, where the ARRAY constructor
        // resolves unknown params to text BEFORE the outer comparison can
        // propagate the column's type, yielding `integer = text`. A 0 entry
        // means "leave this one to inference" (used for str/None/date/uuid/
        // jsonb, whose text→target coercion must be preserved).
        param_oids: ?[]const i32 = null,
    };

    /// One connection to the target `opts` describes, authenticated, chosen
    /// the way `connect` chooses. The TLS context source (when `opts.tls` asks
    /// for TLS) is this connection's own and is freed with it.
    pub fn openAndAuth(allocator: Allocator, opts: Opts, ao: AuthOpts) !Conn {
        const source = try ownSource(allocator, opts);
        errdefer freeSource(allocator, source);
        var conn = try connect(allocator, opts, ao, source, openDeadline(opts), null);
        conn._tls_source = source;
        return conn;
    }

    /// A heap TLS source for a connection opened directly, or null when
    /// `opts.tls` never uses TLS.
    fn ownSource(allocator: Allocator, opts: Opts) !?*TlsSource {
        if (opts.tls.mode == .disable) return null;
        const source = try allocator.create(TlsSource);
        source.* = TlsSource.init(allocator, opts.tls);
        return source;
    }

    fn freeSource(allocator: Allocator, source: ?*TlsSource) void {
        if (source) |s| {
            s.deinit();
            allocator.destroy(s);
        }
    }

    fn openDeadline(opts: Opts) i128 {
        const budget = if (opts.connect_timeout_ms > 0) opts.connect_timeout_ms else DEFAULT_CONNECT_BUDGET_MS;
        return @import("pg.zig").nanoTimestamp() + @as(i128, budget) * std.time.ns_per_ms;
    }

    /// A connection to the first host of `opts`, NOT authenticated: in clear
    /// text when `opts.tls.mode` is disable or allow, over TLS when it asks for
    /// it (`prefer` taking clear text if the server says it has no TLS).
    pub fn open(allocator: Allocator, opts: Opts) !Conn {
        const source = try ownSource(allocator, opts);
        errdefer freeSource(allocator, source);
        const endpoint = firstEndpoint(opts);
        const method: Method = switch (opts.tls.mode) {
            .disable, .allow => .plain,
            .prefer => .tls_if_offered,
            else => .tls,
        };
        var conn = try openOn(allocator, opts, endpoint, source, method, null, openDeadline(opts));
        conn._tls_source = source;
        return conn;
    }

    /// The name a GSSAPI principal is built from for `endpoint`: its host
    /// name, else (a `hostaddr` target that gave none) its address — libpq's
    /// PQhost.
    fn gssHost(endpoint: lib.stream.Endpoint) []const u8 {
        if (endpoint.server_name) |name| if (name.len > 0) return name;
        return endpoint.host;
    }

    /// The GSSAPI library when this attempt on `endpoint` asks for GSS
    /// encryption first, null when it does not (`gss.zig` says when, as
    /// libpq): never under `disable` or on a Unix-domain socket; under
    /// `prefer` only when the library loads and this process has credentials,
    /// and not when `channel_binding=require` (GSS encryption cannot carry
    /// the binding); under `require` always, refused by name when it cannot.
    fn gssEncryptionFor(opts: Opts, ao: AuthOpts, endpoint: lib.stream.Endpoint, deadline_ns: i128) !?*const lib.gss.Api {
        const require = switch (opts.gss.enc_mode) {
            .disable => return null,
            .prefer => false,
            .require => true,
        };
        if (endpoint.isUnix()) {
            if (!require) return null;
            lib.tls.note("GSSAPI encryption is required (gssencmode=require), and it is not supported over a Unix-domain socket", .{});
            return error.GssEncryptionUnixSocket;
        }
        if (!require and ao.channel_binding == .require) return null;
        const api = lib.gss.load() catch |err| {
            if (require) return err;
            // No library: a driver without GSSAPI, which `prefer` reads as
            // no GSS encryption. The reason noted belongs to no failure.
            lib.tls.clearFailure();
            return null;
        };
        if (!try lib.gss.haveCredentials(api, deadline_ns)) {
            if (!require) return null;
            lib.tls.note("GSSAPI encryption is required (gssencmode=require), and there is no credential cache (no Kerberos ticket: kinit)", .{});
            return error.GssNoCredentials;
        }
        return api;
    }

    fn firstEndpoint(opts: Opts) lib.stream.Endpoint {
        if (opts.hosts.len > 0) return endpointOf(opts.hosts[0]);
        return .{ .host = opts.host orelse DEFAULT_HOST, .port = opts.port orelse DEFAULT_PORT };
    }

    /// Where `host` connects: its `hostaddr` when it has one (numeric, no
    /// lookup, the name kept for TLS), else its name.
    fn endpointOf(host: Host) lib.stream.Endpoint {
        if (host.hostaddr) |addr| return .{ .host = addr, .port = host.port, .server_name = host.host, .numeric_only = true };
        return .{ .host = host.host, .port = host.port };
    }

    /// How one attempt on one host carries the session.
    const Method = enum {
        plain,
        /// SSLRequest; a server that answers `N` keeps the socket in clear text.
        tls_if_offered,
        /// TLS or fail: SSLRequest (sslnegotiation=postgres) or straight into
        /// the handshake (sslnegotiation=direct).
        tls,
    };

    /// Connect a socket to `endpoint` and carry it as `method` says, by
    /// `deadline_ns` — after asking for GSS encryption first when `gss_api`
    /// is given (a GSS-encrypted stream takes no TLS; a server that answers
    /// the GSSENCRequest `N` keeps the socket for `method`). Not
    /// authenticated.
    fn openOn(allocator: Allocator, opts: Opts, endpoint: lib.stream.Endpoint, tls_source: ?*TlsSource, method: Method, gss_api: ?*const lib.gss.Api, deadline_ns: i128) !Conn {
        var stream = try Stream.open(allocator, endpoint, deadline_ns);
        errdefer stream.closeWith(allocator);
        if (gss_api) |api| {
            if (try stream.startGss(allocator, api, opts.gss, gssHost(endpoint), deadline_ns) == .refused) {
                if (opts.gss.enc_mode == .require) {
                    lib.tls.note("the server does not support GSSAPI encryption, and gssencmode=require requires it", .{});
                    return error.GssRefusedByServer;
                }
                // Direct TLS must be the first bytes on a connection: the
                // server has read a request on this one, so it starts anew.
                if (method == .tls and tls_source != null and tls_source.?.cfg.negotiation == .direct) {
                    const fresh = try Stream.open(allocator, endpoint, deadline_ns);
                    stream.closeWith(allocator);
                    stream = fresh;
                }
            }
        }
        if (method != .plain and !stream.isGss()) {
            const source = tls_source orelse return error.TlsUnavailable;
            const negotiate = method == .tls_if_offered or source.cfg.negotiation == .postgres;
            const outcome = try stream.startTls(allocator, source, endpoint.tlsName(), negotiate, deadline_ns);
            if (outcome == .refused and method == .tls) {
                lib.tls.note("the server does not support TLS, and sslmode={s} requires it", .{opts.tls.mode.text()});
                return error.TlsRefusedByServer;
            }
        }

        // Where a cancel for this session goes: the address this socket is
        // connected to, not the name again.
        var cancel_target: lib.cancel.Target = .{
            .addr = if (endpoint.isUnix())
                lib.cancel.Address.ofUnix(endpoint.host, endpoint.port)
            else
                lib.cancel.Address.ofSocket(stream.socket),
            .tls_source = if (stream.isTls()) tls_source else null,
            .budget_ms = if (opts.connect_timeout_ms > 0) opts.connect_timeout_ms else DEFAULT_CONNECT_BUDGET_MS,
        };
        cancel_target.setTlsName(endpoint.tlsName());
        if (stream.gss_session) |session| cancel_target.setGss(session.api, opts.gss, gssHost(endpoint));

        const buf = try Buffer.init(allocator, @max(opts.write_buffer orelse 2048, 128));
        errdefer buf.deinit();

        const reader = try Reader.init(allocator, opts.read_buffer orelse 4096, stream);
        errdefer reader.deinit();

        const result_state = try Result.State.init(allocator, opts.result_state_size);
        errdefer result_state.deinit(allocator);

        const param_oids = try allocator.alloc(i32, opts.result_state_size);
        errdefer allocator.free(param_oids);

        return .{
            .err = null,
            ._buf = buf,
            ._cancel = cancel_target,
            ._tls_source = null,
            ._reader = reader,
            ._stream = stream,
            ._err_data = null,
            ._state = .idle,
            ._allocator = allocator,
            ._param_oids = param_oids,
            ._result_state = result_state,
            ._prepared_statements = .{},
            ._stmt_cache_order = .empty,
            ._stmt_cache_max = 256,
            ._pending_deallocates = .empty,
            ._created_at = @import("pg.zig").timestamp(),
        };
    }

    /// Called with the server's refusal when a connect ends on one (an
    /// unknown database, a failed authentication), before the connection that
    /// carried it is freed.
    pub const RefusalSink = *const fn (Allocator, proto.Error) void;

    /// One authenticated connection to the target `opts` describes, by
    /// `deadline_ns`, chosen as libpq chooses
    /// (https://www.postgresql.org/docs/current/libpq-connect.html):
    ///
    /// * Hosts are tried in order (`load_balance_hosts = random`: in an order
    ///   shuffled for this connect). Each is given an equal share of what is
    ///   left of the deadline, so a first host that swallows packets cannot
    ///   spend the whole budget the later ones need.
    /// * A host that cannot be reached, or drops the connection during the
    ///   handshake, or is not the kind of server `target_session_attrs` asks
    ///   for, passes the connect to the next host. A server that REFUSES the
    ///   session (an ErrorResponse during startup — a bad password, an unknown
    ///   database) or a TLS failure ends it: the remaining hosts are not tried,
    ///   as libpq does not.
    /// * On one host, `sslmode` decides the attempts (`tls.zig`): `prefer`
    ///   retries in clear text after a failed TLS handshake or a TLS session
    ///   the server refused, `allow` retries over TLS after a clear-text
    ///   session the server refused.
    /// * `prefer-standby` looks for a standby across every host first, then
    ///   takes any server.
    pub fn connect(allocator: Allocator, opts: Opts, ao: AuthOpts, tls_source: ?*TlsSource, deadline_ns: i128, refusal_sink: ?RefusalSink) !Conn {
        // A TLS reason a connect on this thread noted and nobody took
        // describes some other connect; this one starts with none.
        lib.tls.clearFailure();
        // bounded: one host when the target names none, a stack array of one.
        const single = [1]Host{.{ .host = opts.host orelse DEFAULT_HOST, .port = opts.port orelse DEFAULT_PORT }};
        const hosts: []const Host = if (opts.hosts.len > 0) opts.hosts else &single;
        if (hosts.len > MAX_HOSTS) return error.TooManyHosts;
        // bounded: MAX_HOSTS entries, and the line above refuses a longer list.
        var order: [MAX_HOSTS]u8 = undefined;
        // checked: i is below hosts.len, which is at most MAX_HOSTS (64).
        for (order[0..hosts.len], 0..) |*o, i| o.* = @intCast(i);
        if (opts.load_balance_hosts == .random and hosts.len > 1) shuffle(order[0..hosts.len]);

        // bounded: at most two passes, written out here.
        const passes: []const SessionAttrs = if (opts.target_session_attrs == .prefer_standby)
            &.{ .standby, .any }
        else
            &.{opts.target_session_attrs};

        host_outcomes = .{};
        var last_err: anyerror = error.ConnectionTimedOut;
        for (passes) |want| {
            for (order[0..hosts.len], 0..) |index, n| {
                const now = @import("pg.zig").nanoTimestamp();
                if (now >= deadline_ns) return last_err;
                // checked: n is below hosts.len, so the divisor is at least 1.
                const share = @divTrunc(deadline_ns - now, @as(i128, @intCast(hosts.len - n)));
                const host_deadline = now + share;
                if (connectHost(allocator, opts, ao, tls_source, hosts[index], want, host_deadline, refusal_sink)) |reached| {
                    lib.tls.clearFailure();
                    var conn = reached;
                    conn._host_index = index;
                    return conn;
                } else |err| {
                    host_outcomes.record(hosts[index], want, err);
                    if (!passesToNextHost(err)) return err;
                    last_err = err;
                }
            }
        }
        return last_err;
    }

    /// An error on one host that lets the connect try the next: the host was
    /// not reached, the connection dropped before the session began, or the
    /// server is not the kind `target_session_attrs` asks for.
    fn passesToNextHost(err: anyerror) bool {
        return switch (err) {
            error.WrongSessionType,
            error.ConnectionRefused,
            error.ConnectionTimedOut,
            error.SocketTimedOut,
            error.ConnectionResetByPeer,
            error.BrokenPipe,
            error.EndOfStream,
            error.Closed,
            error.Interrupted,
            error.NetworkUnreachable,
            error.HostUnreachable,
            error.AddressNotAvailable,
            error.DnsResolveFailed,
            error.DnsResolveTimedOut,
            error.UnixSocketNotFound,
            error.UnknownConnectError,
            error.TlsHandshakeTimedOut,
            // libpq: an address it cannot parse passes to the next host.
            error.HostaddrUnparseable,
            => true,
            else => false,
        };
    }

    fn connectHost(allocator: Allocator, opts: Opts, ao: AuthOpts, tls_source: ?*TlsSource, host: Host, want: SessionAttrs, deadline_ns: i128, refusal_sink: ?RefusalSink) !Conn {
        const endpoint = endpointOf(host);
        // The attempts on this host, in order. A Unix-domain socket is never
        // encrypted (as in libpq: there is no network between its ends).
        // bounded: at most two attempts, written out here.
        const methods: []const Method = if (endpoint.isUnix() or tls_source == null) &.{.plain} else switch (opts.tls.mode) {
            .disable => &.{.plain},
            .allow => &.{ .plain, .tls },
            .prefer => &.{ .tls_if_offered, .plain },
            .require, .verify_ca, .verify_full => &.{.tls},
        };
        var host_ao = ao;
        if (host_ao.password == null) host_ao.password = host.passfile_password;
        host_ao.gss = opts.gss;
        host_ao.gss_host = gssHost(endpoint);
        host_ao.deadline_ns = deadline_ns;

        // GSS encryption is asked for first, on the first attempt (libpq's
        // order). Under `prefer` an exchange that fails, or a GSS-encrypted
        // session the server refuses, is retried without it on a new
        // connection by the same method; a server that answers `N` has said
        // it has none, and is not asked again.
        var gss_api = try gssEncryptionFor(opts, host_ao, endpoint, deadline_ns);
        const gss_falls_back = opts.gss.enc_mode == .prefer;
        var i: usize = 0;
        while (i < methods.len) {
            const method = methods[i];
            const last = i + 1 == methods.len;
            var conn = openOn(allocator, opts, endpoint, tls_source, method, gss_api, deadline_ns) catch |err| {
                if (gss_api != null and gss_falls_back and isGssFailure(err)) {
                    gss_api = null;
                    continue;
                }
                // prefer: a TLS handshake that failed is retried in clear text.
                if (!last and method == .tls_if_offered and isTlsFailure(err)) {
                    i += 1;
                    continue;
                }
                return err;
            };
            const gss_used = conn._stream.isGss();
            if (!gss_used) gss_api = null;
            // A server that answered the SSLRequest with `N` has given its
            // answer for this host: there is no clear-text attempt after it.
            const settled = method == .tls_if_offered and !conn._stream.isTls() and !gss_used;
            conn._reader.setDeadline(deadline_ns);
            conn.auth(host_ao) catch |err| {
                if (gss_used and gss_falls_back and (err == error.PG or isGssFailure(err))) {
                    conn.deinit();
                    gss_api = null;
                    continue;
                }
                if (err == error.PG and !last and !settled) {
                    conn.deinit();
                    i += 1;
                    continue;
                }
                if (err == error.PG) if (conn.err) |pg_err| if (refusal_sink) |sink| sink(allocator, pg_err);
                conn.deinit();
                return err;
            };
            if (want != .any) {
                const fits = conn.sessionIs(want) catch |err| {
                    conn.deinit();
                    return err;
                };
                if (!fits) {
                    conn.deinit();
                    return error.WrongSessionType;
                }
            }
            conn._reader.clearDeadline();
            return conn;
        }
        // unreachable: `methods` is never empty, and its last entry returns
        // from the loop on every path.
        unreachable;
    }

    /// A failure of the GSS exchange or of a GSS-encrypted packet — what
    /// `gssencmode=prefer` retries without GSS encryption (libpq's
    /// CONNECTION_FAILED to the next method). Running out of the budget is
    /// not: there is no budget left to retry in.
    pub fn isGssFailure(err: anyerror) bool {
        return switch (err) {
            error.GssHandshakeFailed,
            error.GssInitFailed,
            error.GssTokenTooLarge,
            error.GssPacketTooLarge,
            error.GssNotConfidential,
            error.GssWrapFailed,
            error.GssUnwrapFailed,
            error.GssHostNameMissing,
            => true,
            else => false,
        };
    }

    pub fn isTlsFailure(err: anyerror) bool {
        return switch (err) {
            error.TlsHandshakeFailed, error.TlsCertificateVerifyFailed, error.TlsAlpnMismatch, error.TlsHandshakeTimedOut => true,
            else => false,
        };
    }

    /// Is this session the kind `want` names? Read from the server itself:
    /// whether it is in recovery (a standby) and whether a new transaction is
    /// read-only by default — libpq's two questions.
    fn sessionIs(self: *Conn, want: SessionAttrs) !bool {
        var state = (try self.row("SELECT pg_catalog.pg_is_in_recovery(), pg_catalog.current_setting('transaction_read_only')", .{})) orelse return error.UnexpectedDBMessage;
        defer state.deinit() catch {};
        const in_recovery = try state.get(bool, 0);
        const read_only = std.mem.eql(u8, try state.get([]u8, 1), "on");
        return switch (want) {
            .any, .prefer_standby => true,
            .read_write => !read_only,
            .read_only => read_only,
            .primary => !in_recovery,
            .standby => in_recovery,
        };
    }

    /// Hand this connection's transport (socket and TLS session, buffers,
    /// reader) to a LISTEN connection, freeing everything else.
    pub fn intoTransport(self: *Conn) Transport {
        const allocator = self._allocator;
        if (self._err_data) |err_data| allocator.free(err_data);
        allocator.free(self._param_oids);
        self._result_state.deinit(allocator);
        self._stmt_cache_order.deinit(allocator);
        self._pending_deallocates.deinit(allocator);
        var it = self._prepared_statements.valueIterator();
        while (it.next()) |value_ptr| value_ptr.arena.deinit();
        self._prepared_statements.deinit(allocator);
        // An SSL session holds its own reference to the context.
        freeSource(allocator, self._tls_source);
        return .{ .stream = self._stream, .buf = self._buf, .reader = self._reader };
    }

    pub const Transport = struct { stream: Stream, buf: Buffer, reader: Reader };

    pub fn deinit(self: *Conn) void {
        const allocator = self._allocator;
        if (self._err_data) |err_data| {
            allocator.free(err_data);
        }
        self._buf.deinit();
        self._reader.deinit();
        allocator.free(self._param_oids);
        self._result_state.deinit(allocator);

        // Best-effort Terminate. A courtesy: a broken socket (peer closed,
        // torn-down pinned transaction) fails it silently, and PostgreSQL
        // cleans up on its own.
        self._stream.sendTerminate();
        self._stream.closeWith(allocator);
        // After the stream: the session's SSL holds its own context reference.
        freeSource(allocator, self._tls_source);

        self._stmt_cache_order.deinit(self._allocator);
        self._pending_deallocates.deinit(self._allocator);
        var it = self._prepared_statements.valueIterator();
        while (it.next()) |value_ptr| {
            value_ptr.arena.deinit();
        }
        self._prepared_statements.deinit(self._allocator);
    }

    /// The lease token of the checkout that currently holds this connection.
    /// Read it once, right after the acquire that handed the connection over
    /// (while it is certainly the caller's), and give it back with `release`:
    /// read later, it may be a later holder's.
    pub fn lease(self: *const Conn) u64 {
        return self._lease.load(.acquire);
    }

    /// Give the connection back under the holder's lease (see `Pool.release`).
    /// A connection with no pool is simply closed.
    pub fn release(self: *Conn, lease_token: u64) lib.Pool.ReleaseError!void {
        var pool = self._pool orelse {
            self.deinit();
            return;
        };
        return pool.release(self, lease_token);
    }

    /// Copy what a CancelRequest for this session needs into `out`.
    pub fn fillCancelTarget(self: *const Conn, out: *lib.cancel.Target) void {
        out.* = self._cancel;
    }

    /// The server process id this session runs in (BackendKeyData), 0 when
    /// the server sent none.
    pub fn backendPid(self: *const Conn) i32 {
        return self._cancel.key.pid;
    }

    pub fn queryCount(self: *const Conn) u64 {
        return self._query_count;
    }

    pub fn age(self: *const Conn) i64 {
        return @import("pg.zig").timestamp() - self._created_at;
    }

    // ── LRU stmt cache helpers ──────────────────────────────────────────

    pub fn stmtCacheMoveToEnd(self: *Conn, name: []const u8) void {
        lruMoveToEnd(&self._stmt_cache_order, name);
    }

    /// Atomically insert a prepared-statement describe into both the hashmap
    /// and the LRU order list. If the order-list append fails on OOM, the
    /// hashmap insert is rolled back so the two structures stay consistent.
    /// Caller owns `owned_name` (typically arena-allocated); on success the
    /// hashmap takes ownership.
    pub fn stmtCacheInsert(
        self: *Conn,
        owned_name: []const u8,
        describe: Stmt.Describe,
    ) !void {
        // Pre-reserve the LRU slot first; if this fails we have not yet
        // mutated either container.
        try self._stmt_cache_order.ensureUnusedCapacity(self._allocator, 1);
        try self._prepared_statements.put(self._allocator, owned_name, describe);
        // append is now guaranteed to succeed (capacity reserved above).
        self._stmt_cache_order.appendAssumeCapacity(owned_name);
    }

    pub fn stmtCacheEvictOldest(self: *Conn) void {
        if (self._stmt_cache_order.items.len == 0) return;
        const oldest_name = self._stmt_cache_order.orderedRemove(0);
        if (self._prepared_statements.fetchRemove(oldest_name)) |kv| {
            // Queue the name for server-side DEALLOCATE on next prepare().
            // The name string was allocated in the describe arena, so we must
            // dupe it before freeing that arena.
            const duped = self._allocator.dupe(u8, kv.key) catch {
                // OOM — skip deallocate, statement leaks server-side until disconnect.
                var describe = kv.value;
                describe.arena.deinit();
                return;
            };
            self._pending_deallocates.append(self._allocator, duped) catch {};
            var describe = kv.value;
            describe.arena.deinit();
        }
    }

    /// The extension type OIDs of the database this connection is in: its
    /// pool's, or none for a connection opened outside a pool.
    pub fn extensionOids(self: *const Conn) types.ExtensionOids {
        const pool = self._pool orelse return .{};
        return pool.extensionOids();
    }

    /// Whether text in this session's results is UTF-8 as the server sends it.
    pub fn clientEncodingIsUtf8(self: *const Conn) bool {
        return self._client_encoding == .utf8;
    }

    /// The session's client encoding, as the server last reported it.
    pub fn clientEncoding(self: *const Conn) types.ClientEncoding {
        return self._client_encoding;
    }

    /// Drop every cached statement if the client encoding changed since the
    /// last statement ran: their column names were decoded in the old one.
    /// Each is queued for a server-side DEALLOCATE on the next prepare(), as
    /// an LRU eviction is. Called before any lookup in the statement cache.
    pub fn stmtCacheSyncEncoding(self: *Conn) void {
        if (!self._client_encoding_changed) return;
        self._client_encoding_changed = false;
        while (self._stmt_cache_order.items.len > 0) self.stmtCacheEvictOldest();
    }

    /// Queue a server-side Close of prepared statement `name`, written ahead
    /// of the next prepare()'s Parse in the same pipeline (zero extra round
    /// trips). Unlike `deallocate` — a DEALLOCATE statement, which is an
    /// ERROR when the server holds no such statement and so aborts the
    /// caller's open transaction — a protocol Close of a name the server
    /// does not hold is not an error. For a name this connection prepares
    /// outside the statement cache and re-prepares on every use.
    pub fn queueStatementClose(self: *Conn, name: []const u8) !void {
        const duped = try self._allocator.dupe(u8, name);
        errdefer self._allocator.free(duped);
        try self._pending_deallocates.append(self._allocator, duped);
    }

    /// Evict a specific prepared statement by name — targeted surgical
    /// removal for cached plan error recovery. Unlike `stmtCacheEvictOldest`
    /// which removes the LRU entry, this removes exactly the broken entry
    /// so the retry can re-prepare just that one statement.
    ///
    /// The entry is queued for server-side DEALLOCATE on the next prepare()
    /// call (zero extra round-trips, same as LRU eviction). No-op if the
    /// name is not in the cache.
    pub fn stmtCacheEvict(self: *Conn, name: []const u8) void {
        const removed = self._prepared_statements.fetchRemove(name) orelse return;
        // Remove from LRU order list
        for (self._stmt_cache_order.items, 0..) |item, i| {
            if (std.mem.eql(u8, item, name)) {
                _ = self._stmt_cache_order.orderedRemove(i);
                break;
            }
        }
        // Queue for server-side DEALLOCATE
        const duped = self._allocator.dupe(u8, removed.key) catch {
            var describe = removed.value;
            describe.arena.deinit();
            return;
        };
        self._pending_deallocates.append(self._allocator, duped) catch {};
        var describe = removed.value;
        describe.arena.deinit();
    }

    /// Clear the connection error state. Called before cached-plan retry
    /// so the retry starts with a clean slate. Follows the same pattern
    /// as `release()` which nulls `err` without freeing `_err_data` —
    /// the `_err_data` allocation is reclaimed on next `setErr()` or
    /// `deinit()`.
    pub fn clearErr(self: *Conn) void {
        self.err = null;
    }

    /// Reset session-level state on the connection. Called by pool.release()
    /// before returning the connection to the available list. Clears:
    ///   - SET variables (search_path, statement_timeout, etc.)
    ///   - Open cursors (CLOSE ALL)
    ///   - LISTEN subscriptions (UNLISTEN *)
    ///
    /// Does NOT touch prepared statements — those are managed by the
    /// LRU statement cache and would be wasteful to re-prepare.
    pub fn resetSession(self: *Conn) !void {
        // Reset ALL session-level state on pool release in a SINGLE simple-
        // protocol round trip. The simple Query message accepts multiple
        // `;`-separated statements; PostgreSQL runs them in sequence and
        // replies with one CommandComplete PER statement followed by a single
        // ReadyForQuery. execOpts's read loop already drains every 'C' before
        // the terminating 'Z', so one call collapses what used to be three
        // separate network round-trips (RESET ALL / CLOSE ALL / UNLISTEN *)
        // into one — cutting two round-trips off every pooled release.
        //
        // Uses execOpts (simple protocol), NOT queryOpts — the extended
        // protocol leaves _state in .query until Result.deinit, and since
        // we discard the result, the drain never happens.
        //
        //   RESET ALL  — all SET variables (search_path, statement_timeout, etc.)
        //   CLOSE ALL  — all open cursors (DECLARE CURSOR leftovers)
        //   UNLISTEN * — all LISTEN subscriptions (channel notifications)
        _ = try self.execOpts("RESET ALL; CLOSE ALL; UNLISTEN *", .{}, .{});
    }

    pub fn auth(self: *Conn, opts: AuthOpts) !void {
        if (try lib.auth.auth(&self._stream, &self._buf, &self._reader, opts)) |raw_pg_err| {
            return self.setErr(raw_pg_err);
        }

        while (true) {
            const msg = try self.read();
            switch (msg.type) {
                'Z' => return,
                'K' => {
                    // BackendKeyData: the process id and a secret key of 4
                    // bytes (protocol 3.0) to 256 (3.2). Anything outside that
                    // is not a key this session could be cancelled with, and
                    // a server that sends one is refused by name.
                    self._cancel.key = lib.cancel.Key.parse(msg.data) catch {
                        self._state = .fail;
                        return error.BackendKeyDataInvalid;
                    };
                },
                else => return self.unexpectedDBMessage(),
            }
        }
    }

    pub fn prepare(self: *Conn, sql: []const u8) !Stmt {
        return self.prepareOpts(sql, .{});
    }

    pub fn prepareOpts(self: *Conn, sql: []const u8, opts: QueryOpts) !Stmt {
        var stmt = try Stmt.init(self, opts);
        errdefer stmt.deinit();
        try stmt.prepare(sql, null);
        return stmt;
    }

    pub fn query(self: *Conn, sql: []const u8, values: anytype) !*Result {
        return self.queryOpts(sql, values, .{});
    }

    /// Execute a query via the extended protocol (Parse/Bind/Execute/Sync).
    ///
    /// **CALLER MUST call result.deinit()** to drain the ReadyForQuery
    /// message and transition the connection back to idle state. Failing
    /// to deinit will leave the connection in `.query` state, causing
    /// subsequent queries to fail with `error.ConnectionBusy`.
    ///
    /// Use `errdefer result.deinit()` or `defer result.deinit()` in all
    /// callers to guarantee cleanup on all code paths.
    pub fn queryOpts(self: *Conn, sql: []const u8, values: anytype, opts: QueryOpts) !*Result {
        // Clear previous error at start of each query
        self.err = null;
        lib.types.clearBindFailure();

        if (self.canQuery() == false) {
            trace("queryOpts: ConnectionBusy state={s} sql={s}", .{ @tagName(self._state), sql[0..@min(sql.len, 60)] });
            self.maybeRelease(opts.release_lease);
            return error.ConnectionBusy;
        }
        self._query_count += 1;

        // F5: single release owner for every error exit below. The prepare,
        // cache-hit, bind, and param-count paths used to `return err` while
        // only `stmt.deinit()`-ing — leaking the acquired connection back to
        // nowhere (pool exhaustion). One errdefer releases on ALL error exits;
        // the success path returns the Result, which owns release_lease.
        errdefer self.maybeRelease(opts.release_lease);

        var cached = false;
        var stmt: Stmt = undefined;
        const name = opts.cache_name;

        self.stmtCacheSyncEncoding();
        if (name) |n| {
            if (self._prepared_statements.getPtr(n)) |describe| {
                cached = true;
                trace("queryOpts: CACHE HIT name={s} conn={x} sql={s}", .{ n, @intFromPtr(self), sql[0..@min(sql.len, 60)] });
                stmt = try Stmt.fromDescribe(self, describe, opts);
                errdefer stmt.deinit();

                // Move to end of LRU order (most recently used)
                self.stmtCacheMoveToEnd(n);

                try self._reader.startFlow(stmt.arena.allocator(), opts.timeout);
                try self.write(&.{ 'S', 0, 0, 0, 4 });
                stmt.buf.reset();
                // checked: the parameter count comes from the server's own Describe response, which frames
                // it as a 16-bit field, so it is exactly what prepareForBind takes.
                try stmt.prepareForBind(@intCast(describe.param_oids.len));
            }
        }

        if (cached == false) {
            // Check if the last ReadyForQuery said we're in a transaction
            trace("queryOpts: CACHE MISS name={s} conn={x} state={s} qcount={d} stmt_cache_size={d} sql={s}", .{
                if (name) |n| n else "(none)",
                @intFromPtr(self),
                @tagName(self._state),
                self._query_count,
                self._prepared_statements.count(),
                sql[0..@min(sql.len, 80)],
            });
            stmt = try Stmt.init(self, opts);

            errdefer stmt.deinit();
            if (name) |n| {
                // Evict LRU if cache is full
                if (self._stmt_cache_order.items.len >= self._stmt_cache_max) {
                    self.stmtCacheEvictOldest();
                }

                var describe_arena = ArenaAllocator.init(self._allocator);
                errdefer describe_arena.deinit();
                try stmt.prepare(sql, describe_arena.allocator());

                const owned_name = try describe_arena.allocator().dupe(u8, n);
                try self.stmtCacheInsert(owned_name, .{
                    .arena = describe_arena,
                    .param_oids = stmt.param_oids,
                    .result_state = stmt.result_state,
                });
            } else {
                try stmt.prepare(sql, null);
            }
        }

        trace("queryOpts: prepare done, binding {d} params conn={x} sql={s}", .{
            @as(u32, values.len), @intFromPtr(self), sql[0..@min(sql.len, 60)],
        });

        {
            errdefer stmt.deinit();
            if (values.len != stmt.param_count) {
                return error.WrongNumberOfParameters;
            }

            inline for (values) |value| {
                try stmt.bind(value);
            }
        }

        trace("queryOpts: executing conn={x} sql={s}", .{ @intFromPtr(self), sql[0..@min(sql.len, 60)] });
        return stmt.execute() catch |err| {
            trace("queryOpts: EXECUTE FAILED err={s} conn={x} state={s} sql={s}", .{
                @errorName(err),
                @intFromPtr(self),
                @tagName(self._state),
                sql[0..@min(sql.len, 80)],
            });
            if (self.err) |pg_err| {
                trace("queryOpts: PG ERROR: SQLSTATE {s}", .{pg_err.code});
            }
            stmt.deinit();
            // conn release handled by the top-level errdefer (F5)
            return err;
        };
    }

    pub fn row(self: *Conn, sql: []const u8, values: anytype) !?QueryRow {
        return self._row(.safe, sql, values, .{});
    }

    pub fn rowUnsafe(self: *Conn, sql: []const u8, values: anytype) !?QueryRowUnsafe {
        return self._row(.unsafe, sql, values, .{});
    }

    pub fn rowOpts(self: *Conn, sql: []const u8, values: anytype, opts: QueryOpts) !?QueryRow {
        return self._row(.safe, sql, values, opts);
    }

    pub fn rowUnsafeOpts(self: *Conn, sql: []const u8, values: anytype, opts: QueryOpts) !?QueryRowUnsafe {
        return self._row(.unsafe, sql, values, opts);
    }

    fn _row(self: *Conn, comptime fail_mode: lib.FailMode, sql: []const u8, values: anytype, opts: QueryOpts) !(if (fail_mode == .safe) ?QueryRow else ?QueryRowUnsafe) {
        var result = try self.queryOpts(sql, values, opts);
        errdefer result.deinit();

        if (comptime fail_mode == .safe) {
            return .{
                .result = result,
                .row = try result.next() orelse {
                    result.deinit();
                    return null;
                },
            };
        }

        return .{
            .result = result,
            .row = try result.nextUnsafe() orelse {
                result.deinit();
                return null;
            },
        };
    }

    // Execute a query that does not return rows
    pub fn exec(self: *Conn, sql: []const u8, values: anytype) !?i64 {
        return self.execOpts(sql, values, .{});
    }

    pub fn execOpts(self: *Conn, sql: []const u8, values: anytype, opts: QueryOpts) !?i64 {
        self.err = null;
        lib.types.clearBindFailure();
        if (self.canQuery() == false) {
            return error.ConnectionBusy;
        }
        var buf = &self._buf;
        buf.reset();

        if (values.len == 0) {
            try self._reader.startFlow(opts.allocator, opts.timeout);
            defer self._reader.endFlow() catch {
                // this can only fail in extreme conditions (OOM) and it will only impact
                // the next query (and if the app is using the pool, the pool will try to
                // recover from this anyways)
                self._state = .fail;
            };
            const simple_query = proto.Query{ .sql = sql };
            try simple_query.write(buf);
            // no longer idle, we're now in a query
            lib.metrics.query();
            self._state = .query;
            try self.write(buf.string());
        } else {
            // OPTIMIZATION NOTE: For parameterized execute (non-SELECT), we use the
            // full queryOpts path which includes a Describe phase. The Describe is
            // needed on first execution to learn parameter types, but is already
            // skipped for cached statements (via Stmt.fromDescribe). The uncached
            // path could be optimized to skip Describe and send Parse+Bind+Execute+Sync
            // in one round-trip, but this requires knowing parameter OIDs upfront.
            // For now, the prepared statement cache handles the hot path efficiently —
            // use cache_name on frequently-executed statements for best performance.
            const result = try self.queryOpts(sql, values, opts);
            result.deinit();
        }

        return self.readExecResponse();
    }

    /// Read what the server sends for a statement whose rows nobody keeps,
    /// through its ReadyForQuery: the affected-row count, or null for a
    /// command whose tag carries none. Every way an executed statement ends
    /// goes through here -- the simple-protocol message, and the extended
    /// protocol's tail behind BindComplete at any number of parameters
    /// (`db.zig` `execDmlDynamic` binds past the compile-time arities and
    /// finishes here too).
    ///
    /// A server error ends with the ReadyForQuery that follows it read, so the
    /// connection's `_state` and `_in_block` say where the session stands and
    /// the next statement reads its own answer. Without that read the
    /// connection stays in `.query` with the server's last word on the wire:
    /// every later statement is refused as busy, and a block's ROLLBACK cannot
    /// be sent. Any other failure has already marked the connection `.fail`.
    pub fn readExecResponse(self: *Conn) !?i64 {
        // affected can be null, so we need a separate boolean to track if we
        // actually have a response.
        var affected: ?i64 = null;
        while (true) {
            const msg = self.read() catch |err| {
                if (err == error.PG) {
                    self.readyForQuery() catch {};
                }
                return err;
            };
            switch (msg.type) {
                'C' => {
                    // A counting command's tag without a well-formed count is
                    // refused: the statement's outcome is unknown, and the
                    // ReadyForQuery behind it is unread, so the connection is
                    // not reusable.
                    const cc = proto.CommandComplete.parse(msg.data) catch {
                        self._state = .fail;
                        return error.MalformedCommandTag;
                    };
                    affected = cc.rowsAffected() catch |err| {
                        self._state = .fail;
                        return err;
                    };
                },
                'Z' => return affected,
                'T' => affected = 0,
                'D' => affected = (affected orelse 0) + 1,
                else => return self.unexpectedDBMessage(),
            }
        }
    }

    pub fn begin(self: *Conn) !void {
        self._state = .transaction;
        _ = try self.execOpts("begin", .{}, .{});
    }

    pub fn commit(self: *Conn) !void {
        _ = try self.execOpts("commit", .{}, .{});
    }

    // We don't use `execOpts` here because rollback can be called at any point
    // and we want to send this command even if the conn is in a fail state.
    // So we issue the rollback, no matter what state we're in.
    // It's also possible rollback was called while we were reading results,
    // so we need to keep reading replies until we get a ready to query state,
    // just skipping over any data rows or any other in-flight messages there
    // might be.
    pub fn rollback(self: *Conn) !void {
        var buf = &self._buf;
        buf.reset();

        const state = self._state;

        const simple_query = proto.Query{ .sql = "rollback" };
        try simple_query.write(buf);
        try self.write(buf.string());
        while (true) {
            const msg = self.read() catch |err| {
                if (state != .fail and err == error.PG) {
                    self.readyForQuery() catch {};
                }
                return err;
            };
            switch (msg.type) {
                'Z' => return,
                'C', 'T', 'D', 'n' => {},
                else => return self.unexpectedDBMessage(),
            }
        }
    }

    /// The statement in flight was refused between its round trips because a
    /// cancel reached the server while it sat idle (`cancel.beforeNextRound`),
    /// and the caller is told SQLSTATE 57014. A cancel that took effect would
    /// have failed the statement on the server, and inside a transaction
    /// block that aborts the transaction: COMMIT then rolls back and every
    /// later statement is refused with 25P02. The client-side refusal leaves
    /// the server's transaction healthy, with whatever earlier rounds of the
    /// statement already did (an `executemany`'s earlier batches) — a caller
    /// that caught the 57014 and committed committed half a statement. So the
    /// server is made to fail the transaction the same way: one statement
    /// that raises `query_canceled`, whose error is the cancel's own.
    ///
    /// Outside a transaction block there is nothing to fail (the refused
    /// statement ran nothing, or its caller rolls back the transaction it
    /// opened itself); an already failed transaction stays failed. The
    /// refusal's own report (the bind-failure record) is kept: this neither
    /// clears it nor leaves the raised error in `err`. A connection on which
    /// the transaction does not end up failed is marked `.fail`, so the next
    /// use rolls the transaction back before anything else runs on it.
    pub fn failTransactionAfterRefusedRound(self: *Conn) void {
        if (self._state != .transaction) return;
        var buf = &self._buf;
        buf.reset();
        const raise = proto.Query{ .sql = "DO $hd_refused_round$BEGIN RAISE EXCEPTION USING ERRCODE = 'query_canceled', MESSAGE = 'canceling statement due to user request: the cancel reached the server between the statement''s round trips, so its next round was not sent and the transaction is aborted, as a cancel that took effect aborts it'; END$hd_refused_round$" };
        raise.write(buf) catch {
            self._state = .fail;
            return;
        };
        self.write(buf.string()) catch return;
        // ErrorResponse (any: one from a server without PL/pgSQL fails the
        // transaction just as well), then ReadyForQuery, whose status byte
        // sets `_state`.
        while (true) {
            const msg = self.read() catch |err| {
                if (err == error.PG) continue;
                // A broken wire is already `.fail`; out of memory keeping the
                // error left the ReadyForQuery unread.
                self._state = .fail;
                return;
            };
            switch (msg.type) {
                'Z' => break,
                'C' => {},
                else => {
                    self._state = .fail;
                    return;
                },
            }
        }
        self.err = null;
        if (self._state != .transaction_failed) self._state = .fail;
    }

    pub fn deallocate(self: *Conn, cache_name: []const u8) !void {
        if (self._prepared_statements.fetchRemove(cache_name)) |kv| {
            // Also drop the name from the LRU order list. The name is owned by the
            // arena we're about to deinit, so leaving it in _stmt_cache_order would
            // make the next stmtCacheMoveToEnd/Evict run mem.eql on freed memory
            // (UAF) — mirror stmtCacheEvict's orderedRemove.
            for (self._stmt_cache_order.items, 0..) |item, i| {
                if (std.mem.eql(u8, item, cache_name)) {
                    _ = self._stmt_cache_order.orderedRemove(i);
                    break;
                }
            }
            kv.value.arena.deinit();
        }
        const allocator = self._allocator;
        const sql = try allocator.print("deallocate {s}", .{cache_name});
        defer allocator.free(sql);
        _ = try self.execOpts(sql, .{}, .{});
    }

    // Should not be called directly
    pub fn peekForError(self: *Conn) !void {
        const data = (try self._reader.peekForError()) orelse return;
        try self.readyForQuery();
        return self.setErr(data);
    }

    // Should not be called directly
    pub fn read(self: *Conn) !lib.Message {
        var reader = &self._reader;
        while (true) {
            const msg = reader.next() catch |err| {
                self._state = .fail;
                return err;
            };
            switch (msg.type) {
                'Z' => {
                    // ReadyForQuery carries a 1-byte transaction-status
                    // indicator. The length is server-controlled: a desynced or
                    // hostile peer can send a zero-length 'Z' body, so guard
                    // before indexing data[0] (UB under ReleaseFast otherwise).
                    if (msg.data.len < 1) return self.unexpectedDBMessage();
                    self._state = switch (msg.data[0]) {
                        'I' => .idle,
                        'T' => .transaction,
                        // Preserve PostgreSQL's failed-transaction state. An unsolicited
                        // full ROLLBACK here destroys caller savepoints and earlier writes.
                        'E' => .transaction_failed,
                        // Any other status byte is an out-of-spec value from a
                        // desynced/hostile peer. `unreachable` was UB under
                        // ReleaseFast (and a panic under ReleaseSafe) on
                        // server-controlled data — fail the connection instead.
                        else => return self.unexpectedDBMessage(),
                    };
                    self._in_block = msg.data[0] != 'I';
                    return msg;
                },
                // ParameterStatus: a server setting's new value. Only the
                // client encoding changes what the connection holds — the
                // column names of its cached statements are in it.
                'S' => {
                    const key = "client_encoding\x00";
                    if (std.mem.startsWith(u8, msg.data, key)) {
                        self._client_encoding_changed = true;
                        self._client_encoding = types.ClientEncoding.fromParameterValue(msg.data[key.len..]);
                    }
                },
                'N' => {}, // NoticeResponse: warnings/info from server — informational, no action needed
                'E' => return self.setErr(msg.data),
                else => return msg,
            }
        }
    }

    pub fn write(self: *Conn, data: []const u8) !void {
        self._stream.writeAll(data) catch |err| {
            self._state = .fail;
            return err;
        };
    }

    fn setErr(self: *Conn, data: []const u8) error{ PG, OutOfMemory } {
        const allocator = self._allocator;

        // The proto.Error that we're about to create is going to reference data.
        // But data is owned by our Reader and its lifetime doesn't necessarily match
        // what we want here. So we're going to dupe it and make the connection own
        // the data so it can tie its lifecycle to the error.

        // That means clearing out any previous duped error data we had
        if (self._err_data) |err_data| {
            allocator.free(err_data);
        }

        const owned = try allocator.dupe(u8, data);
        self._err_data = owned;
        self.err = proto.Error.parse(owned);
        // The SQLSTATE and severity only: a refused session's message echoes
        // the role or database name it was sent, which a malformed connection
        // string can make a credential (pool.zig `noteServerRefusal`).
        if (TRACE) {
            if (self.err) |e| {
                std.debug.print("[PG.CONN] setErr: severity={s} code={s}\n", .{ e.severity, e.code });
            }
        }
        return error.PG;
    }

    pub fn unexpectedDBMessage(self: *Conn) error{UnexpectedDBMessage} {
        self._state = .fail;
        return error.UnexpectedDBMessage;
    }

    fn canQuery(self: *Conn) bool {
        const state = self._state;
        if (state == .idle or state == .transaction or state == .transaction_failed) {
            return true;
        }
        if (state == .fail) {
            // Attempt recovery: send ROLLBACK to clear any failed transaction
            trace("canQuery: state=fail, attempting ROLLBACK recovery", .{});
            self.rollback() catch {
                trace("canQuery: ROLLBACK failed, connection unrecoverable", .{});
                return false;
            };
            trace("canQuery: recovered to state={s}", .{@tagName(self._state)});
            return self._state == .idle;
        }
        return false;
    }

    /// Give the connection back when the query was asked to (`release_lease`).
    /// A refusal (`error.StaleLease`) means this checkout was already given
    /// back; the pool has counted it and there is nothing left to do here.
    inline fn maybeRelease(self: *Conn, rel: ?u64) void {
        if (rel) |token| {
            self.release(token) catch {};
        }
    }

    // should not be called directly
    pub fn readyForQuery(self: *Conn) !void {
        const msg = try self.read();
        if (msg.type != 'Z') {
            return self.unexpectedDBMessage();
        }
    }

    // ── Pipeline: batch N queries in a single round-trip ─────────────────
    //
    // Uses the simple query protocol: writes N 'Q' messages to the buffer,
    // sends them all in one write(), then reads N result sets.
    // Each query gets its own Result with rows + column metadata.
    //
    // Performance: eliminates (N-1) network round-trips for N independent queries.

    pub const PipelineQuery = struct {
        sql: []const u8,
    };

    pub const PipelineResults = struct {
        results: []PipelineResultEntry,
        allocator: Allocator,

        pub const PipelineResultEntry = struct {
            column_names: [][]const u8,
            column_oids: []i32,
            rows: [][]Result.State.Value,
            err: ?[]const u8,
            // Whether the server refused this query, and its SQLSTATE. Apart
            // from `err` because the message's copy can be lost to memory
            // pressure while the failure itself must still be reported.
            failed: bool = false,
            // bounded: a SQLSTATE is five characters by the protocol, and the
            // pipeline copies a server code in only when it is exactly five.
            err_code: [5]u8 = "XX000".*,
        };

        pub fn deinit(self: *PipelineResults) void {
            for (self.results) |*entry| {
                for (entry.column_names) |name| self.allocator.free(name);
                self.allocator.free(entry.column_names);
                self.allocator.free(entry.column_oids);
                for (entry.rows) |rv| self.allocator.free(rv);
                self.allocator.free(entry.rows);
                if (entry.err) |e| self.allocator.free(e);
            }
            self.allocator.free(self.results);
        }
    };

    pub fn pipeline(self: *Conn, queries: []const PipelineQuery) !*PipelineResults {
        if (!self.canQuery()) return error.ConnectionBusy;
        if (queries.len == 0) {
            const results = try self._allocator.create(PipelineResults);
            results.* = .{ .results = &.{}, .allocator = self._allocator };
            return results;
        }

        // checked: a count of the queries in a pipeline the caller assembled in memory, so it
        // is a non-negative usize by construction.
        self._query_count += @intCast(queries.len);

        // 1. Write all Query messages to buffer
        self._buf.reset();
        for (queries) |q| {
            const query_msg = proto.Query{ .sql = q.sql };
            try query_msg.write(&self._buf);
        }

        // 2. Single write to socket
        try self.write(self._buf.string());

        // 3. Start reading responses
        try self._reader.startFlow(self._allocator, null);

        // 4. Allocate results
        const alloc = self._allocator;
        const entries = try alloc.alloc(PipelineResults.PipelineResultEntry, queries.len);
        for (entries) |*e| {
            e.column_names = &.{};
            e.column_oids = &.{};
            e.rows = &.{};
            e.err = null;
            e.failed = false;
            e.err_code = "XX000".*;
        }
        // F9: without this, any error return mid-read (a fatal I/O/protocol
        // error, or an OOM while duping a row) leaked `entries` plus every
        // already-filled entry's column/row allocations. Frees exactly what
        // PipelineResults.deinit frees, so cleanup is identical on either path.
        errdefer {
            for (entries) |*entry| {
                for (entry.column_names) |name| alloc.free(name);
                alloc.free(entry.column_names);
                alloc.free(entry.column_oids);
                for (entry.rows) |rv| alloc.free(rv);
                alloc.free(entry.rows);
                if (entry.err) |e| alloc.free(e);
            }
            alloc.free(entries);
        }

        // 5. Read results for each query
        var query_idx: usize = 0;
        while (query_idx < queries.len) {
            var col_names: std.ArrayList([]const u8) = .empty;
            var col_oids: std.ArrayList(i32) = .empty;
            var rows: std.ArrayList([]Result.State.Value) = .empty;
            // F9: these in-progress lists aren't owned by `entries` until the
            // toOwnedSlice calls below, so they need their own errdefers or
            // they leak on a mid-query error. After toOwnedSlice the lists are
            // empty, so these become no-ops (ownership moved into `entries`,
            // freed by the entries errdefer) — no double free.
            errdefer {
                for (col_names.items) |name| alloc.free(name);
                col_names.deinit(alloc);
            }
            errdefer col_oids.deinit(alloc);
            errdefer {
                for (rows.items) |rv| alloc.free(rv);
                rows.deinit(alloc);
            }

            // Read messages until CommandComplete for this query
            while (true) {
                const msg = self.read() catch |err| {
                    // F9: read() converts a server ErrorResponse ('E') into
                    // error.PG *before* the switch below ever sees it — so the
                    // old 'E' case was dead and a failing query used to throw
                    // out of pipeline(), leaving the trailing ReadyForQuery
                    // unread and _state=.idle (a desynced conn later reused).
                    // Per-query server errors are recorded and recovered from
                    // (the trailing 'Z' is consumed below); anything else is a
                    // fatal desync, so mark the conn failed so the pool
                    // replaces it instead of silently reusing it.
                    if (err == error.PG) {
                        entries[query_idx].failed = true;
                        if (self.err) |pg_err| {
                            // bounded: this duplicates the server's error message for the
                            // caller, and null is the field's "no message" value. Under memory
                            // pressure the error itself still travels and only its text is
                            // lost, which is the right thing to drop when there is no memory to
                            // hold it.
                            entries[query_idx].err = alloc.dupe(u8, pg_err.message) catch null;
                            if (pg_err.code.len == 5) entries[query_idx].err_code = pg_err.code[0..5].*;
                        }
                        break;
                    }
                    self._state = .fail;
                    return err;
                };
                switch (msg.type) {
                    'T' => {
                        // RowDescription — parse column metadata
                        const data = msg.data;
                        // 2-byte column count is server-controlled: guard before
                        // reading it (a truncated 'T' body would OOB otherwise).
                        if (data.len < 2) return self.unexpectedDBMessage();
                        const ncols = std.mem.readInt(u16, data[0..2], .big);
                        var offset: usize = 2;
                        for (0..ncols) |_| {
                            // Column name (null-terminated)
                            const name_end = std.mem.findPos(u8, data, offset, &.{0}) orelse break;
                            const name = try alloc.dupe(u8, data[offset..name_end]);
                            try col_names.append(alloc, name);
                            offset = name_end + 1;
                            // table_oid(4) + col_num(2) + type_oid(4) + type_size(2) + type_mod(4) + format(2) = 18
                            if (offset + 18 <= data.len) {
                                const oid = std.mem.readInt(i32, data[offset + 6 ..][0..4], .big);
                                try col_oids.append(alloc, oid);
                                offset += 18;
                            }
                        }
                    },
                    'D' => {
                        // DataRow — parse row values. Every per-column length is
                        // attacker-controlled wire data; parseDataRow bounds-checks
                        // each one (see result.zig:_next for the mirror guard).
                        const row_vals = parseDataRow(alloc, msg.data) catch |err| {
                            self._state = .fail;
                            return err;
                        };
                        try rows.append(alloc, row_vals);
                    },
                    'C' => {
                        // CommandComplete — this query is done
                        break;
                    },
                    // 'E' (ErrorResponse) is unreachable here: self.read()
                    // intercepts it and returns error.PG, handled in the catch
                    // above (F9).
                    'Z' => {
                        // ReadyForQuery — shouldn't happen mid-pipeline in simple protocol
                        // but handle gracefully
                        break;
                    },
                    else => {
                        // Skip unknown messages (NoticeResponse, etc.)
                    },
                }
            }

            entries[query_idx].column_names = try col_names.toOwnedSlice(alloc);
            entries[query_idx].column_oids = try col_oids.toOwnedSlice(alloc);
            entries[query_idx].rows = try rows.toOwnedSlice(alloc);

            // Consume ReadyForQuery after each query in simple protocol
            const rfq = try self.read();
            if (rfq.type != 'Z') {
                return self.unexpectedDBMessage();
            }

            query_idx += 1;
        }

        const results = try alloc.create(PipelineResults);
        results.* = .{ .results = entries, .allocator = alloc };
        return results;
    }
};

/// Parse a DataRow ('D') message body (`data` begins at the 2-byte column
/// count) into owned column values. Every length prefix here is attacker-
/// controlled wire data, so this mirrors result.zig:_next: guard the count
/// read, guard `offset+4 <= data.len` before each length, reject `length < -1`
/// before `@intCast`, and confirm the sliced payload stays in bounds. On any
/// error the already-duped payloads and the row slice are freed (no leak).
fn parseDataRow(alloc: Allocator, data: []const u8) ![]Result.State.Value {
    if (data.len < 2) return error.InvalidDataRow;
    const ncols = std.mem.readInt(u16, data[0..2], .big);
    const row_vals = try alloc.alloc(Result.State.Value, ncols);
    var filled: usize = 0;
    errdefer {
        for (row_vals[0..filled]) |v| if (!v.is_null) alloc.free(v.data);
        alloc.free(row_vals);
    }
    var offset: usize = 2;
    for (0..ncols) |ci| {
        const data_start = offset + 4;
        if (data_start > data.len) return error.InvalidDataRow;
        const length = std.mem.readInt(i32, data[offset..data_start][0..4], .big);
        offset = data_start;
        if (length == -1) {
            row_vals[ci] = .{ .is_null = true, .data = &.{} };
        } else {
            if (length < -1) return error.InvalidDataRow;
            // checked: a length below -1 is refused on the line above and the -1 NULL case took
            // the other branch, so this is non-negative; the next line refuses an end past the
            // payload.
            const data_end = data_start + @as(usize, @intCast(length));
            if (data_end > data.len) return error.InvalidDataRow;
            row_vals[ci] = .{ .is_null = false, .data = try alloc.dupe(u8, data[data_start..data_end]) };
            offset = data_end;
        }
        filled = ci + 1;
    }
    return row_vals;
}

const t = lib.testing;

/// Move the entry equal to `name` to the end of an LRU order list.
///
/// The list holds the statement cache's OWN keys — the names the hashmap
/// owns, inserted by `stmtCacheInsert`. This moved the matching entry by
/// removing it and appending `name`, which is the CALLER's slice (a query's
/// `cache_name`, alive only for that query). After the first cache hit the
/// list held a pointer into memory the caller then released, and the next
/// lookup's `mem.eql` read it: under one thread the bytes were usually still
/// the name, under many the allocator had handed them to someone else and the
/// read faulted. It also allocated on every hit and dropped the entry when that
/// allocation failed. The stored key is kept and rotated to the end in place.
fn lruMoveToEnd(order: *std.ArrayList([]const u8), name: []const u8) void {
    const items = order.items;
    for (items, 0..) |item, i| {
        if (!std.mem.eql(u8, item, name)) continue;
        const stored = item;
        std.mem.copyForwards([]const u8, items[i .. items.len - 1], items[i + 1 ..]);
        items[items.len - 1] = stored;
        return;
    }
}

test "lruMoveToEnd keeps the stored key, never the caller's slice" {
    const alloc = std.testing.allocator;
    var order: std.ArrayList([]const u8) = .empty;
    defer order.deinit(alloc);
    const owned = [_][]const u8{ "hd_0", "hd_1", "hd_2" };
    for (owned) |k| try order.append(alloc, k);

    // The caller names the entry through its own buffer, then reuses it.
    var callers_buf = "hd_0".*;
    lruMoveToEnd(&order, &callers_buf);
    @memset(&callers_buf, 'X');

    try std.testing.expectEqual(@as(usize, 3), order.items.len);
    try std.testing.expectEqualStrings("hd_1", order.items[0]);
    try std.testing.expectEqualStrings("hd_2", order.items[1]);
    // The moved entry is the stored key (same pointer), still reading its name.
    try std.testing.expectEqual(owned[0].ptr, order.items[2].ptr);
    try std.testing.expectEqualStrings("hd_0", order.items[2]);

    // A name not in the list changes nothing; the last entry moves to itself.
    lruMoveToEnd(&order, "absent");
    lruMoveToEnd(&order, "hd_0");
    try std.testing.expectEqualStrings("hd_0", order.items[2]);
}

test "parseDataRow: valid row with data + null columns" {
    // 2 cols: col0 = "hi" (len 2), col1 = NULL (len -1)
    const frame = [_]u8{
        0, 2, // column count = 2
        0, 0, 0, 2, 'h', 'i', // col0: length 2, "hi"
        0xFF, 0xFF, 0xFF, 0xFF, // col1: length -1 (NULL)
    };
    const row = try parseDataRow(t.allocator, &frame);
    defer {
        for (row) |v| if (!v.is_null) t.allocator.free(v.data);
        t.allocator.free(row);
    }
    try t.expectEqual(@as(usize, 2), row.len);
    try t.expectEqual(false, row[0].is_null);
    try t.expectString("hi", row[0].data);
    try t.expectEqual(true, row[1].is_null);
}

test "parseDataRow: truncated count is rejected" {
    try t.expectError(error.InvalidDataRow, parseDataRow(t.allocator, &[_]u8{0}));
    try t.expectError(error.InvalidDataRow, parseDataRow(t.allocator, &[_]u8{}));
}

test "parseDataRow: missing length bytes is rejected" {
    // count says 1 column but no 4-byte length follows
    try t.expectError(error.InvalidDataRow, parseDataRow(t.allocator, &[_]u8{ 0, 1, 0, 0 }));
}

test "parseDataRow: length overflowing the frame is rejected" {
    // count=1, length=100 but only 1 payload byte present
    const frame = [_]u8{ 0, 1, 0, 0, 0, 100, 'x' };
    try t.expectError(error.InvalidDataRow, parseDataRow(t.allocator, &frame));
}

test "parseDataRow: negative length below -1 is rejected" {
    // count=1, length=-2 (0xFFFFFFFE) — must reject before @intCast
    const frame = [_]u8{ 0, 1, 0xFF, 0xFF, 0xFF, 0xFE };
    try t.expectError(error.InvalidDataRow, parseDataRow(t.allocator, &frame));
}

test "Conn: auth trust (no pass)" {
    try t.requireFixture();
    var conn = try Conn.open(t.allocator, .{});
    defer conn.deinit();
    try conn.auth(.{ .username = "pgz_user_nopass", .database = "postgres" });
}

test "Conn: auth unknown user" {
    try t.requireFixture();
    var conn = try Conn.open(t.allocator, .{});
    defer conn.deinit();
    try t.expectError(error.PG, conn.auth(.{ .username = "does_not_exist" }));
    try t.expectEqual(true, std.mem.find(u8, conn.err.?.message, "user \"does_not_exist\"") != null);
}

test "Conn: auth cleartext password" {
    try t.requireFixture();
    {
        var conn = try Conn.open(t.allocator, .{});
        defer conn.deinit();
        try t.expectError(error.PG, conn.auth(.{ .username = "pgz_user_clear" }));
        try t.expectString("empty password returned by client", conn.err.?.message);
    }

    {
        var conn = try Conn.open(t.allocator, .{});
        defer conn.deinit();
        try t.expectError(error.PG, conn.auth(.{ .username = "pgz_user_clear", .password = "wrong" }));
        try t.expectString("password authentication failed for user \"pgz_user_clear\"", conn.err.?.message);
    }

    {
        var conn = try Conn.open(t.allocator, .{});
        defer conn.deinit();
        try conn.auth(.{ .username = "pgz_user_clear", .password = "pgz_user_clear_pw", .database = "postgres" });
    }
}

test "Conn: auth scram-sha-256 password" {
    try t.requireFixture();
    {
        var conn = try Conn.open(t.allocator, .{});
        defer conn.deinit();
        try t.expectError(error.PG, conn.auth(.{ .username = "pgz_user_scram_sha256" }));
        try t.expectString("password authentication failed for user \"pgz_user_scram_sha256\"", conn.err.?.message);
    }

    {
        var conn = try Conn.open(t.allocator, .{});
        defer conn.deinit();
        try t.expectError(error.PG, conn.auth(.{ .username = "pgz_user_scram_sha256", .password = "wrong" }));
        try t.expectString("password authentication failed for user \"pgz_user_scram_sha256\"", conn.err.?.message);
    }

    {
        var conn = try Conn.open(t.allocator, .{});
        defer conn.deinit();
        try conn.auth(.{ .username = "pgz_user_scram_sha256", .password = "pgz_user_scram_sha256_pw", .database = "postgres" });
    }
}

test "Conn: exec rowsAffected" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        const n = try c.exec("insert into simple_table values ('exec_insert_a'), ('exec_insert_b')", .{});
        try t.expectEqual(2, n.?);
    }

    {
        const n = try c.exec("update simple_table set value = 'exec_insert_a' where value = 'exec_insert_a'", .{});
        try t.expectEqual(1, n.?);
    }

    {
        const n = try c.exec("delete from simple_table where value like 'exec_insert%'", .{});
        try t.expectEqual(2, n.?);
    }

    {
        try t.expectEqual(null, try c.exec("begin", .{}));
        try t.expectEqual(null, try c.exec("end", .{}));
    }
}

test "Conn: exec with values rowsAffected" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        const n = try c.exec("insert into simple_table values ($1), ($2)", .{ "exec_insert_args_a", "exec_insert_args_b" });
        try t.expectEqual(2, n.?);
    }
}

test "Conn: exec query that returns rows" {
    var c = t.connect(.{});
    defer c.deinit();
    _ = try c.exec("insert into simple_table values ('exec_sel_1'), ('exec_sel_2')", .{});
    try t.expectEqual(0, c.exec("select * from simple_table where value = 'none'", .{}));
    try t.expectEqual(2, c.exec("select * from simple_table where value like $1", .{"exec_sel_%"}));
}

test "Conn: parse error" {
    var c = t.connect(.{});
    defer c.deinit();
    try t.expectError(error.PG, c.query("selct 1", .{}));

    const err = c.err.?;
    try t.expectString("42601", err.code);
    try t.expectString("ERROR", err.severity);
    try t.expectString("syntax error at or near \"selct\"", err.message);

    // connection is still usable
    try t.expectEqual(2, t.scalar(&c, "select 2"));
}

test "Conn: Query within Query error" {
    var c = t.connect(.{});
    defer c.deinit();
    var rows = try c.query("select 1", .{});
    defer rows.deinit();

    try t.expectError(error.ConnectionBusy, c.row("select 2", .{}));
    try t.expectEqual(1, (try rows.nextUnsafe()).?.get(i32, 0));
}

test "PG: type support" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();
    var bytea1 = [_]u8{ 0, 1 };
    var bytea2 = [_]u8{ 255, 253, 253 };

    {
        const result = c.exec(
            \\
            \\ insert into all_types (
            \\   id,
            \\   col_int2, col_int2_arr,
            \\   col_int4, col_int4_arr,
            \\   col_int8, col_int8_arr,
            \\   col_float4, col_float4_arr,
            \\   col_float8, col_float8_arr,
            \\   col_bool, col_bool_arr,
            \\   col_text, col_text_arr,
            \\   col_bytea, col_bytea_arr,
            \\   col_enum, col_enum_arr,
            \\   col_uuid, col_uuid_arr,
            \\   col_numeric, col_numeric_arr,
            \\   col_timestamp, col_timestamp_arr,
            \\   col_timestamptz, col_timestamptz_arr,
            \\   col_json, col_json_arr,
            \\   col_jsonb, col_jsonb_arr,
            \\   col_char, col_char_arr,
            \\   col_charn, col_charn_arr,
            \\   col_cidr, col_cidr_arr,
            \\   col_inet, col_inet_arr,
            \\   col_macaddr, col_macaddr_arr,
            \\   col_macaddr8, col_macaddr8_arr
            \\ ) values (
            \\   $1,
            \\   $2, $3,
            \\   $4, $5,
            \\   $6, $7,
            \\   $8, $9,
            \\   $10, $11,
            \\   $12, $13,
            \\   $14, $15,
            \\   $16, $17,
            \\   $18, $19,
            \\   $20, $21,
            \\   $22, $23,
            \\   $24, $25,
            \\   $26, $27,
            \\   $28, $29,
            \\   $30, $31,
            \\   $32, $33,
            \\   $34, $35,
            \\   $36, $37,
            \\   $38, $39,
            \\   $40, $41,
            \\   $42, $43
            \\ )
        , .{
            1,
            @as(i16, 382),
            [_]i16{ -9000, 9001 },
            @as(i32, -96534),
            [_]i32{-4929123},
            @as(i64, 8983919283),
            [_]i64{ 8888848483, 0, -1 },
            @as(f32, 1.2345),
            [_]f32{ 4.492, -0.000021 },
            @as(f64, -48832.3233231),
            [_]f64{ 393.291133, 3.1144 },
            true,
            [_]bool{ false, true },
            "a text column",
            [_][]const u8{ "it's", "over", "9000" },
            [_]u8{ 0, 0, 2, 255, 255, 255 },
            &[_][]u8{ &bytea1, &bytea2 },
            "val1",
            [_][]const u8{ "val1", "val2" },
            "b7cc282f-ec43-49be-8e09-aafab0104915",
            [_][]const u8{ "166B4751-D702-4FB9-9A2A-CD6B69ED18D6", "ae2f475f-8070-41b7-ba33-86bba8897bde" },
            1234.567,
            [_]f64{ 0, -1.1, std.math.nan(f64), std.math.inf(f32), 12345.000101 },
            "2023-10-23T15:33:13Z",
            [_][]const u8{ "2010-02-10T08:22:07Z", "0003-04-05T06:07:08.123456" },
            "2024-11-23T16:34:14Z",
            [_][]const u8{ "2011-03-11T09:23:05Z", "0002-03-04T05:06:02.0000991" },
            "{\"count\":1.3}",
            [_][]const u8{ "[1,2,3]", "{\"rows\":[{\"a\": true}]}" },
            "{\"over\":9000}",
            [_][]const u8{ "[true,false]", "{\"cols\":[{\"z\": 0.003}]}" },
            79,
            [_]u8{ '1', 'z', '!' },
            "Teg",
            [_][]const u8{ &.{ 78, 82 }, "hi" },
            "192.168.100.128/25",
            [_][]const u8{ "10.1.2", "2001:4f8:3:ba::/64" },
            "::ffff:1.2.3.0/120",
            [_][]const u8{ "127.0.0.1/32", "2001:4f8:3:ba:2e0:81ff:fe22:d1f1/128" },
            "08:00:2b:01:02:03",
            [_][]const u8{ "08002b:010203", "0800-2b01-0204" },
            "09:01:3b:21:21:03:04:05",
            [_][]const u8{ "ffeeddccbbaa9988", "01-02-03-04-05-06-07-09" },
        });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query(
        \\ select
        \\   id,
        \\   col_int2, col_int2_arr,
        \\   col_int4, col_int4_arr,
        \\   col_int8, col_int8_arr,
        \\   col_float4, col_float4_arr,
        \\   col_float8, col_float8_arr,
        \\   col_bool, col_bool_arr,
        \\   col_text, col_text_arr,
        \\   col_bytea, col_bytea_arr,
        \\   col_enum, col_enum_arr,
        \\   col_uuid, col_uuid_arr,
        \\   col_numeric, col_numeric_arr,
        \\   col_timestamp, col_timestamp_arr,
        \\   col_timestamptz, col_timestamptz_arr,
        \\   col_json, col_json_arr,
        \\   col_jsonb, col_jsonb_arr,
        \\   col_char, col_char_arr,
        \\   col_charn, col_charn_arr,
        \\   col_cidr, col_cidr_arr,
        \\   col_inet, col_inet_arr,
        \\   col_macaddr, col_macaddr_arr,
        \\   col_macaddr8, col_macaddr8_arr
        \\ from all_types where id = $1
    , .{1});
    defer result.deinit();

    // used for our arrays
    const aa = t.arena.allocator();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(1, row.get(i32, 0));

    {
        // smallint & smallint[]
        try t.expectEqual(382, row.get(i16, 1));
        try t.expectSlice(i16, &.{ -9000, 9001 }, try row.iterator(i16, 2).alloc(aa));
    }

    {
        // int & int[]
        try t.expectEqual(-96534, row.get(i32, 3));
        try t.expectSlice(i32, &.{-4929123}, try row.iterator(i32, 4).alloc(aa));
    }

    {
        // bigint & bigint[]
        try t.expectEqual(8983919283, row.get(i64, 5));
        try t.expectSlice(i64, &.{ 8888848483, 0, -1 }, try row.iterator(i64, 6).alloc(aa));
    }

    {
        // float4, float4[]
        try t.expectEqual(1.2345, row.get(f32, 7));
        try t.expectSlice(f32, &.{ 4.492, -0.000021 }, try row.iterator(f32, 8).alloc(aa));
    }

    {
        // float8, float8[]
        try t.expectEqual(-48832.3233231, row.get(f64, 9));
        try t.expectSlice(f64, &.{ 393.291133, 3.1144 }, try row.iterator(f64, 10).alloc(aa));
    }

    {
        // bool, bool[]
        try t.expectEqual(true, row.get(bool, 11));
        try t.expectSlice(bool, &.{ false, true }, try row.iterator(bool, 12).alloc(aa));
    }

    {
        // text, text[]
        try t.expectString("a text column", row.get([]u8, 13));
        const arr = try row.iterator([]const u8, 14).alloc(aa);
        try t.expectEqual(3, arr.len);
        try t.expectString("it's", arr[0]);
        try t.expectString("over", arr[1]);
        try t.expectString("9000", arr[2]);
    }

    {
        // bytea, bytea[]
        try t.expectSlice(u8, &.{ 0, 0, 2, 255, 255, 255 }, row.get([]const u8, 15));
        const arr = try row.iterator([]u8, 16).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectSlice(u8, &bytea1, arr[0]);
        try t.expectSlice(u8, &bytea2, arr[1]);
    }

    {
        // enum, emum[]
        try t.expectString("val1", row.get([]u8, 17));
        const arr = try row.iterator([]const u8, 18).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("val1", arr[0]);
        try t.expectString("val2", arr[1]);
    }

    {
        //uuid, uuid[]
        try t.expectSlice(u8, &.{ 183, 204, 40, 47, 236, 67, 73, 190, 142, 9, 170, 250, 176, 16, 73, 21 }, row.get([]u8, 19));
        const arr = try row.iterator([]const u8, 20).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectSlice(u8, &.{ 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 214 }, arr[0]);
        try t.expectSlice(u8, &.{ 174, 47, 71, 95, 128, 112, 65, 183, 186, 51, 134, 187, 168, 137, 123, 222 }, arr[1]);
    }

    {
        // numeric, numeric[]
        try t.expectEqual(1234.567, row.get(f64, 21));
        const arr = try row.iterator(types.Numeric, 22).alloc(aa);
        try t.expectEqual(5, arr.len);
        try expectNumeric(arr[0], "0.0");
        try expectNumeric(arr[1], "-1.1");
        try expectNumeric(arr[2], "nan");
        try expectNumeric(arr[3], "inf");
        try expectNumeric(arr[4], "12345.000101");
    }

    {
        //timestamp, timestamp[]
        try t.expectEqual(1698075193000000, row.get(i64, 23));
        try t.expectSlice(i64, &.{ 1265790127000000, -62064381171876544 }, try row.iterator(i64, 24).alloc(aa));
    }

    {
        //timestamptz, timestamptz[]
        try t.expectEqual(1732379654000000, row.get(i64, 25));
        try t.expectSlice(i64, &.{ 1299835385000000, -62098685637999901 }, try row.iterator(i64, 26).alloc(aa));
    }

    {
        // json, json[]
        try t.expectString("{\"count\":1.3}", row.get([]u8, 27));
        const arr = try row.iterator([]const u8, 28).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("[1,2,3]", arr[0]);
        try t.expectString("{\"rows\":[{\"a\": true}]}", arr[1]);
    }

    {
        // jsonb, jsonb[]
        try t.expectString("{\"over\": 9000}", row.get([]u8, 29));
        const arr = try row.iterator([]const u8, 30).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("[true, false]", arr[0]);
        try t.expectString("{\"cols\": [{\"z\": 0.003}]}", arr[1]);
    }

    {
        // char, char[]
        try t.expectEqual(79, row.get(u8, 31));
        const arr = try row.iterator(u8, 32).alloc(aa);
        try t.expectEqual(3, arr.len);
        try t.expectEqual('1', arr[0]);
        try t.expectEqual('z', arr[1]);
        try t.expectEqual('!', arr[2]);
    }

    {
        // charn, charn[] — col_charn is char(3). The driver preserves bpchar's
        // blank padding (faithful to what PG stores; it does not silently strip
        // trailing spaces): "Teg" fills the width exactly, while the 2-char array
        // elements come back padded to 3 ("NR ", "hi ").
        try t.expectString("Teg", row.get([]u8, 33));
        const arr = try row.iterator([]u8, 34).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("NR ", arr[0]);
        try t.expectString("hi ", arr[1]);
    }

    {
        // cidr, cidr[]
        const cidr = row.get(types.Cidr, 35);
        try t.expectEqual(25, cidr.netmask);
        try t.expectEqual(.v4, cidr.family);
        try t.expectString(&.{ 192, 168, 100, 128 }, cidr.address);

        const arr = try row.iterator(types.Cidr, 36).alloc(aa);
        try t.expectEqual(2, arr.len);

        try t.expectEqual(24, arr[0].netmask);
        try t.expectEqual(.v4, arr[0].family);
        try t.expectString(&.{ 10, 1, 2, 0 }, arr[0].address);

        try t.expectEqual(64, arr[1].netmask);
        try t.expectEqual(.v6, arr[1].family);
        try t.expectSlice(u8, &.{ 32, 1, 4, 248, 0, 3, 0, 186, 0, 0, 0, 0, 0, 0, 0, 0 }, arr[1].address);
    }

    {
        // inet, inet[]
        const inet = row.get(types.Cidr, 37);
        try t.expectEqual(120, inet.netmask);
        try t.expectEqual(.v6, inet.family);
        try t.expectString(&.{ 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 255, 255, 1, 2, 3, 0 }, inet.address);

        const arr = try row.iterator(types.Cidr, 38).alloc(aa);
        try t.expectEqual(2, arr.len);

        try t.expectEqual(32, arr[0].netmask);
        try t.expectEqual(.v4, arr[0].family);
        try t.expectString(&.{ 127, 0, 0, 1 }, arr[0].address);

        try t.expectEqual(128, arr[1].netmask);
        try t.expectEqual(.v6, arr[1].family);
        try t.expectSlice(u8, &.{ 32, 1, 4, 248, 0, 3, 0, 186, 2, 224, 129, 255, 254, 34, 209, 241 }, arr[1].address);
    }

    {
        // macaddr, macaddr[]
        try t.expectSlice(u8, &.{ 8, 0, 43, 1, 2, 3 }, row.get([]u8, 39));

        const arr = try row.iterator([]u8, 40).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectSlice(u8, &.{ 8, 0, 43, 1, 2, 3 }, arr[0]);
        try t.expectSlice(u8, &.{ 8, 0, 43, 1, 2, 4 }, arr[1]);
    }

    {
        // macaddr8, macaddr8[]
        try t.expectSlice(u8, &.{ 9, 1, 59, 33, 33, 3, 4, 5 }, row.get([]u8, 41));

        const arr = try row.iterator([]u8, 42).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectSlice(u8, &.{ 255, 238, 221, 204, 187, 170, 153, 136 }, arr[0]);
        try t.expectSlice(u8, &.{ 1, 2, 3, 4, 5, 6, 7, 9 }, arr[1]);
    }

    try t.expectEqual(null, try result.next());
}

// For ambiguous types, the above "type support" test is using the text-representation
// This test will use the binary representation of each of the ambiguous types
test "PG: binary support" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();

    {
        const result = c.exec(
            \\
            \\ insert into all_types (
            \\   id,
            \\   col_uuid, col_uuid_arr,
            \\   col_timestamp, col_timestamp_arr,
            \\   col_timestamptz, col_timestamptz_arr,
            \\   col_numeric, col_numeric_arr,
            \\   col_macaddr, col_macaddr_arr,
            \\   col_macaddr8, col_macaddr8_arr
            \\ ) values (
            \\   $1,
            \\   $2, $3,
            \\   $4, $5,
            \\   $6, $7,
            \\   $8, $9,
            \\   $10, $11,
            \\   $12, $13
            \\ )
        , .{
            2,
            "8ef35d64-f99f-4d7e-a736-96ccaade627c",
            // uuid[] elements are the uuid's text, as a scalar uuid is.
            [_][]const u8{ "358c3b25-0194-488b-82c5-b5282c6d7fa5", "39CBDA61-2526-466B-B674-187DEC7B75F7" },
            169804639500713,
            [_]i64{ 169804639500713, -94668480000000 },
            169804639500714,
            [_]i64{ 169804639500714, -94668480000001 },
            "-394956.2221",
            [_][]const u8{ "1.0008", "-987.110", "-inf" },
            &[_]u8{ 1, 2, 3, 4, 5, 6 },
            [_][]const u8{ &.{ 0, 1, 0, 2, 0, 3 }, &.{ 255, 0, 254, 1, 253, 2 } },
            &[_]u8{ 1, 2, 3, 4, 5, 6, 7, 8 },
            [_][]const u8{ &.{ 0, 1, 0, 2, 0, 3, 4, 0 }, &.{ 255, 0, 254, 1, 253, 2, 3, 252 } },
        });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query(
        \\ select
        \\   col_uuid, col_uuid_arr,
        \\   col_timestamp, col_timestamp_arr,
        \\   col_timestamptz, col_timestamptz_arr,
        \\   col_numeric, col_numeric_arr,
        \\   col_macaddr, col_macaddr_arr,
        \\   col_macaddr8, col_macaddr8_arr
        \\ from all_types where id = $1
    , .{2});
    defer result.deinit();

    // used for our arrays
    const aa = t.arena.allocator();

    const row = (try result.nextUnsafe()) orelse unreachable;

    {
        //uuid, uuid[]
        try t.expectString("8ef35d64-f99f-4d7e-a736-96ccaade627c", &(try types.UUID.toString(row.get([]u8, 0))));

        const arr = try row.iterator([]const u8, 1).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("358c3b25-0194-488b-82c5-b5282c6d7fa5", &(try types.UUID.toString(arr[0])));
        try t.expectString("39cbda61-2526-466b-b674-187dec7b75f7", &(try types.UUID.toString(arr[1])));
    }

    {
        //timestamp, timestamp[]
        try t.expectEqual(169804639500713, row.get(i64, 2));
        try t.expectSlice(i64, &.{ 169804639500713, -94668480000000 }, try row.iterator(i64, 3).alloc(aa));
    }

    {
        //timestamptz, timestamptz[]
        try t.expectEqual(169804639500714, row.get(i64, 4));
        try t.expectSlice(i64, &.{ 169804639500714, -94668480000001 }, try row.iterator(i64, 5).alloc(aa));
    }

    {
        //numeric, numeric[]
        try t.expectEqual(-394956.2221, row.get(f64, 6));
        try t.expectSlice(f64, &.{ 1.0008, -987.110, -std.math.inf(f64) }, try row.iterator(f64, 7).alloc(aa));
    }

    {
        //macaddr, macaddr[]
        try t.expectSlice(u8, &.{ 1, 2, 3, 4, 5, 6 }, row.get([]u8, 8));
        const arr = try row.iterator([]u8, 9).alloc(aa);
        try t.expectSlice(u8, &.{ 0, 1, 0, 2, 0, 3 }, arr[0]);
        try t.expectSlice(u8, &.{ 255, 0, 254, 1, 253, 2 }, arr[1]);
    }

    {
        //macaddr8, macaddr8[]
        try t.expectSlice(u8, &.{ 1, 2, 3, 4, 5, 6, 7, 8 }, row.get([]u8, 10));
        const arr = try row.iterator([]u8, 11).alloc(aa);
        try t.expectSlice(u8, &.{ 0, 1, 0, 2, 0, 3, 4, 0 }, arr[0]);
        try t.expectSlice(u8, &.{ 255, 0, 254, 1, 253, 2, 3, 252 }, arr[1]);
    }

    try t.expectEqual(null, try result.next());
}

test "PG: null support" {
    var c = t.connect(.{});
    defer c.deinit();
    {
        const result = c.exec(
            \\
            \\ insert into all_types (
            \\   id,
            \\   col_int2, col_int2_arr,
            \\   col_int4, col_int4_arr,
            \\   col_int8, col_int8_arr,
            \\   col_float4, col_float4_arr,
            \\   col_float8, col_float8_arr,
            \\   col_bool, col_bool_arr,
            \\   col_text, col_text_arr,
            \\   col_bytea, col_bytea_arr,
            \\   col_enum, col_enum_arr,
            \\   col_uuid, col_uuid_arr,
            \\   col_numeric, col_numeric_arr,
            \\   col_timestamp, col_timestamp_arr,
            \\   col_json, col_json_arr,
            \\   col_jsonb, col_jsonb_arr,
            \\   col_char, col_char_arr,
            \\   col_charn, col_charn_arr
            \\ ) values (
            \\   $1,
            \\   $2, $3,
            \\   $4, $5,
            \\   $6, $7,
            \\   $8, $9,
            \\   $10, $11,
            \\   $12, $13,
            \\   $14, $15,
            \\   $16, $17,
            \\   $18, $19,
            \\   $20, $21,
            \\   $22, $23,
            \\   $24, $25,
            \\   $26, $27,
            \\   $28, $29,
            \\   $30, $31,
            \\   $32, $33
            \\ )
        , .{
            3,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
        });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query(
        \\ select
        \\   id,
        \\   col_int2, col_int2_arr,
        \\   col_int4, col_int4_arr,
        \\   col_int8, col_int8_arr,
        \\   col_float4, col_float4_arr,
        \\   col_float8, col_float8_arr,
        \\   col_bool, col_bool_arr,
        \\   col_text, col_text_arr,
        \\   col_bytea, col_bytea_arr,
        \\   col_enum, col_enum_arr,
        \\   col_uuid, col_uuid_arr,
        \\   col_numeric, 'numeric[] placeholder',
        \\   col_timestamp, col_timestamp_arr,
        \\   col_json, col_json_arr,
        \\   col_jsonb, col_jsonb_arr,
        \\   col_char, col_char_arr,
        \\   col_charn, col_charn_arr
        \\ from all_types where id = $1
    , .{3});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(null, row.get(?i16, 1));
    try t.expectEqual(true, row.iterator(i16, 2).is_null);

    try t.expectEqual(null, row.get(?i32, 3));
    try t.expectEqual(true, row.iterator(i32, 4).is_null);

    try t.expectEqual(null, row.get(?i64, 5));
    try t.expectEqual(true, row.iterator(i64, 6).is_null);

    try t.expectEqual(null, row.get(?f32, 7));
    try t.expectEqual(true, row.iterator(f32, 8).is_null);

    try t.expectEqual(null, row.get(?f64, 9));
    try t.expectEqual(true, row.iterator(f64, 10).is_null);

    try t.expectEqual(null, row.get(?bool, 11));
    try t.expectEqual(true, row.iterator(bool, 12).is_null);

    try t.expectEqual(null, row.get(?[]u8, 13));
    try t.expectEqual(true, row.iterator([]u8, 14).is_null);

    try t.expectEqual(null, row.get(?[]const u8, 15));
    try t.expectEqual(true, row.iterator([]const u8, 16).is_null);

    try t.expectEqual(null, row.get(?[]const u8, 17));
    try t.expectEqual(true, row.iterator([]const u8, 18).is_null);

    try t.expectEqual(null, row.get(?[]u8, 19));
    try t.expectEqual(true, row.iterator([]const u8, 20).is_null);

    try t.expectEqual(null, row.get(?[]u8, 21));
    try t.expectEqual(null, row.get(?f64, 21));

    try t.expectEqual(null, row.get(?i64, 23));
    try t.expectEqual(true, row.iterator(i64, 24).is_null);

    try t.expectEqual(null, row.get(?[]u8, 25));
    try t.expectEqual(true, row.iterator([]const u8, 26).is_null);

    try t.expectEqual(null, row.get(?[]u8, 27));
    try t.expectEqual(true, row.iterator([]const u8, 28).is_null);

    try t.expectEqual(null, row.get(?u8, 29));
    try t.expectEqual(true, row.iterator(u8, 30).is_null);

    try t.expectEqual(null, row.get(?u8, 31));
    try t.expectEqual(true, row.iterator(u8, 32).is_null);

    try t.expectEqual(null, try result.next());
}

test "PG: query column names" {
    var c = t.connect(.{});
    defer c.deinit();
    {
        // hyperdjango defaults column_names to true (the native JSON path needs
        // them); request it off explicitly to cover the empty case.
        var result = try c.queryOpts("select 1 as id, 'leto' as name", .{}, .{ .column_names = false });
        try t.expectEqual(0, result.column_names.len);
        try result.drain();
        result.deinit();
    }

    {
        var result = try c.queryOpts("select 1 as id, 'leto' as name", .{}, .{ .column_names = true });
        defer result.deinit();
        try t.expectEqual(2, result.column_names.len);
        try t.expectString("id", result.column_names[0]);
        try t.expectString("name", result.column_names[1]);
    }
}

test "PG: JSON struct" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        const result = c.exec(
            \\
            \\ insert into all_types (id, col_json, col_jsonb)
            \\ values ($1, $2, $3)
        , .{ 4, DummyStruct{ .id = 1, .name = "Leto" }, &DummyStruct{ .id = 2, .name = "Ghanima" } });

        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query("select col_json, col_jsonb from all_types where id = $1", .{4});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectString("{\"id\":1,\"name\":\"Leto\"}", row.get([]u8, 0));
    try t.expectString("{\"id\": 2, \"name\": \"Ghanima\"}", row.get(?[]const u8, 1).?);
}

test "Conn: prepare" {
    var c = t.connect(.{});
    defer c.deinit();

    var stmt = try c.prepare("select $1::int where $2");
    try stmt.bind(938);
    try stmt.bind(true);

    var result = try stmt.execute();
    defer result.deinit();

    var row = (try result.next()) orelse unreachable;
    try t.expectEqual(938, row.get(i32, 0));

    try t.expectEqual(null, try result.next());
}

test "PG: row" {
    var c = t.connect(.{});
    defer c.deinit();

    const r1 = try c.row("select 1 where $1", .{false});
    try t.expectEqual(null, r1);

    var r2 = (try c.rowUnsafe("select 2 where $1", .{true})) orelse unreachable;
    try t.expectEqual(2, r2.get(i32, 0));
    try r2.deinit();

    // make sure the conn is still valid after a successful row
    var r3 = (try c.rowUnsafe("select $1::int where $2", .{ 3, true })) orelse unreachable;
    try t.expectEqual(3, r3.get(i32, 0));
    try r3.deinit();

    // make sure the conn is still valid after MoreThanOneRow error
    var r4 = (try c.rowUnsafe("select $1::text where $2", .{ "hi", true })) orelse unreachable;
    try t.expectString("hi", r4.get([]u8, 0));
    try r4.deinit();
}

test "PG: begin/commit" {
    var c = t.connect(.{});
    defer c.deinit();

    try c.begin();
    _ = try c.exec("delete from simple_table", .{});
    _ = try c.exec("insert into simple_table values ($1)", .{"begin_commit"});
    try c.commit();

    var row = (try c.rowUnsafe("select value from simple_table", .{})).?;
    defer row.deinit() catch {};

    try t.expectString("begin_commit", row.get([]u8, 0));
}

test "PG: begin/rollback" {
    var c = t.connect(.{});
    defer c.deinit();

    _ = try c.exec("delete from simple_table", .{});
    try c.begin();
    _ = try c.exec("insert into simple_table values ($1)", .{"begin_commit"});
    try c.rollback();

    const row = try c.row("select value from simple_table", .{});
    try t.expectEqual(null, row);
}

test "PG: bind enums" {
    var c = t.connect(.{});
    defer c.deinit();

    _ = try c.exec(
        \\ insert into all_types (id, col_enum, col_enum_arr, col_text, col_text_arr)
        \\ values (5, $1, $2, $3, $4)
    , .{ DummyEnum.val1, &[_]DummyEnum{ DummyEnum.val1, DummyEnum.val2 }, DummyEnum.val2, [_]DummyEnum{ DummyEnum.val2, DummyEnum.val1 } });

    var row = (try c.rowUnsafe(
        \\ select col_enum, col_text, col_enum_arr, col_text_arr
        \\ from all_types
        \\ where id = 5
    , .{})) orelse unreachable;
    defer row.deinit() catch {};

    try t.expectString("val1", row.get([]u8, 0));
    try t.expectString("val2", row.get([]u8, 1));

    var arena = std.heap.ArenaAllocator.init(t.allocator);
    defer arena.deinit();
    const aa = arena.allocator();

    {
        const arr = try row.iterator([]const u8, 2).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("val1", arr[0]);
        try t.expectString("val2", arr[1]);
    }

    {
        const arr = try row.iterator([]const u8, 3).alloc(aa);
        try t.expectEqual(2, arr.len);
        try t.expectString("val2", arr[0]);
        try t.expectString("val1", arr[1]);
    }
}

test "PG: numeric" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();

    {
        // read
        var row = (try c.rowUnsafe(
            \\ select 'nan'::numeric, '+Inf'::numeric, '-Inf'::numeric,
            \\ 0::numeric, 0.0::numeric, -0.00009::numeric, -999999.888880::numeric,
            \\ 0.000008, 999999.888807::numeric, 123456.78901234::numeric(14, 8)
        , .{})).?;
        defer row.deinit() catch {};

        try t.expectEqual(true, std.math.isNan(row.get(f64, 0)));
        try t.expectEqual(true, std.math.isInf(row.get(f64, 1)));
        try t.expectEqual(true, std.math.isNegativeInf(row.get(f64, 2)));
        try t.expectEqual(0, row.get(f64, 3));
        try t.expectEqual(0, row.get(f64, 4));
        try t.expectEqual(-0.00009, row.get(f64, 5));
        try t.expectEqual(-999999.888880, row.get(f64, 6));
        try t.expectEqual(0.000008, row.get(f64, 7));
        try t.expectEqual(999999.888807, row.get(f64, 8));
        try t.expectEqual(123456.78901234, row.get(f64, 9));
    }

    {
        // write + write
        var row = (try c.rowUnsafe(
            \\ select
            \\   $1::numeric, $2::numeric, $3::numeric,
            \\   $4::numeric, $5::numeric, $6::numeric,
            \\   $7::numeric, $8::numeric, $9::numeric,
            \\   $10::numeric, $11::numeric, $12::numeric,
            \\   $13::numeric, $14::numeric, $15::numeric,
            \\   $16::numeric, $17::numeric, $18::numeric,
            \\   $19::numeric, $20::numeric, $21::numeric,
            \\   $22::numeric, $23::numeric, $24::numeric,
            \\   $25::numeric, $26::numeric, $27::numeric[]
        , .{ -0.00089891, 939293122.0001101, "-123.4560991", std.math.nan(f64), std.math.inf(f64), -std.math.inf(f64), std.math.nan(f32), std.math.inf(f32), -std.math.inf(f32), 1.1, 12.98, 123.987, 1234.9876, 12345.98765, 123456.987654, 1234567.9876543, 12345678.98765432, 123456789.987654321, @as(f64, 0), @as(f64, 1), 0, 1, 999999999.9999999, @as(f64, 999999999.9999999), -999999999.9999999, @as(f64, -999999999.9999999), &[_][]const u8{ "1.1", "-0.0034" } })).?;
        defer row.deinit() catch {};

        {
            // test the pg.Numeric fields
            const numeric = row.get(types.Numeric, 1);
            try t.expectEqual(939293122.0001101, numeric.toFloat());
            try t.expectEqual(2, numeric.weight);
            try t.expectEqual(.positive, numeric.sign);
            try t.expectEqual(7, numeric.scale);
            try t.expectSlice(u8, &.{ 0, 9, 15, 89, 12, 50, 0, 1, 3, 242 }, numeric.digits);
        }

        try expectNumeric(row.get(types.Numeric, 0), "-0.00089891");
        try expectNumeric(row.get(types.Numeric, 1), "939293122.0001101");
        try expectNumeric(row.get(types.Numeric, 2), "-123.4560991");

        try expectNumeric(row.get(types.Numeric, 3), "nan");
        try expectNumeric(row.get(types.Numeric, 4), "inf");
        try expectNumeric(row.get(types.Numeric, 5), "-inf");

        try expectNumeric(row.get(types.Numeric, 6), "nan");
        try expectNumeric(row.get(types.Numeric, 7), "inf");
        try expectNumeric(row.get(types.Numeric, 8), "-inf");

        try expectNumeric(row.get(types.Numeric, 9), "1.1");
        try expectNumeric(row.get(types.Numeric, 10), "12.98");
        try expectNumeric(row.get(types.Numeric, 11), "123.987");
        try expectNumeric(row.get(types.Numeric, 12), "1234.9876");
        try expectNumeric(row.get(types.Numeric, 13), "12345.98765");
        try expectNumeric(row.get(types.Numeric, 14), "123456.987654");
        try expectNumeric(row.get(types.Numeric, 15), "1234567.9876543");
        try expectNumeric(row.get(types.Numeric, 16), "12345678.98765432");
        try expectNumeric(row.get(types.Numeric, 17), "123456789.987654321");
        try expectNumeric(row.get(types.Numeric, 18), "0.0");
        try expectNumeric(row.get(types.Numeric, 19), "1.0");
        try expectNumeric(row.get(types.Numeric, 20), "0.0");
        try expectNumeric(row.get(types.Numeric, 21), "1.0");
        try expectNumeric(row.get(types.Numeric, 22), "999999999.9999999");
        try expectNumeric(row.get(types.Numeric, 23), "999999999.9999999");
        try expectNumeric(row.get(types.Numeric, 24), "-999999999.9999999");
        try expectNumeric(row.get(types.Numeric, 25), "-999999999.9999999");

        const arr = try row.iterator(types.Numeric, 26).alloc(t.arena.allocator());
        try t.expectEqual(2, arr.len);
        try t.expectEqual(1.1, arr[0].toFloat());
        try t.expectDelta(-0.0034, arr[1].toFloat(), 0.00000001);
    }
}

// char array encoding is a little special, so let's test variants
test "PG: char" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();

    // read
    var row = (try c.rowUnsafe(
        \\ select $1::char[], $2::char[], $3::char[], $4::char[]
    , .{ &[_]u8{','}, &[_]u8{ ',', '"' }, &[_]u8{ '\\', 'a', ' ' }, &[_]u8{ 'z', '@' } })).?;
    defer row.deinit() catch {};

    // used for our arrays
    const aa = t.arena.allocator();

    try t.expectSlice(u8, &.{','}, try row.iterator(u8, 0).alloc(aa));
    try t.expectSlice(u8, &.{ ',', '"' }, try row.iterator(u8, 1).alloc(aa));
    try t.expectSlice(u8, &.{ '\\', 'a', ' ' }, try row.iterator(u8, 2).alloc(aa));
    try t.expectSlice(u8, &.{ 'z', '@' }, try row.iterator(u8, 3).alloc(aa));
}

test "PG: bind []const u8" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();
    const value: []const u8 = "hello";

    {
        const result = c.exec("insert into all_types (id, col_text) values ($1, $2)", .{ 6, value });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query("select id, col_text from all_types where id = $1", .{6});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(6, row.get(i32, 0));
    try t.expectString("hello", row.get([]u8, 1));
}

test "PG: bind []?i64" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();
    const values = [_]?i64{ 1, null, 3 };

    {
        const result = c.exec("insert into all_types (id, col_int8_arr) values ($1, $2)", .{ 7, values });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query("select id, col_int8_arr from all_types where id = $1", .{7});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(7, row.get(i32, 0));
    {
        const arr = try row.iterator(?i64, 1).alloc(t.arena.allocator());
        try t.expectEqual(3, arr.len);
        try t.expectEqual(1, arr[0]);
        try t.expectEqual(null, arr[1]);
        try t.expectEqual(3, arr[2]);
    }
}

test "PG: bind []?f64" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();
    const values = [_]?f64{ null, null, 0.2, null };

    {
        const result = c.exec("insert into all_types (id, col_float8_arr) values ($1, $2)", .{ 8, values });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query("select id, col_float8_arr from all_types where id = $1", .{8});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(8, row.get(i32, 0));
    {
        const arr = try row.iterator(?f64, 1).alloc(t.arena.allocator());
        try t.expectEqual(4, arr.len);
        try t.expectEqual(null, arr[0]);
        try t.expectEqual(null, arr[1]);
        try t.expectEqual(0.2, arr[2]);
        try t.expectEqual(null, arr[3]);
    }
}

test "PG: bind []?bool" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();
    const values = [_]?bool{ null, true, false, null };

    {
        const result = c.exec("insert into all_types (id, col_bool_arr) values ($1, $2)", .{ 9, values });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query("select id, col_bool_arr from all_types where id = $1", .{9});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(9, row.get(i32, 0));
    {
        const arr = try row.iterator(?bool, 1).alloc(t.arena.allocator());
        try t.expectEqual(4, arr.len);
        try t.expectEqual(null, arr[0]);
        try t.expectEqual(true, arr[1]);
        try t.expectEqual(false, arr[2]);
        try t.expectEqual(null, arr[3]);
    }
}

test "PG: bind []?[]const u8" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();
    const values = [_]?[]const u8{ "hello", null, null };

    {
        const result = c.exec("insert into all_types (id, col_text_arr) values ($1, $2)", .{ 10, values });
        if (result) |affected| {
            try t.expectEqual(1, affected);
        } else |err| {
            try t.fail(c, err);
        }
    }

    var result = try c.query("select id, col_text_arr from all_types where id = $1", .{10});
    defer result.deinit();

    const row = (try result.nextUnsafe()) orelse unreachable;
    try t.expectEqual(10, row.get(i32, 0));
    {
        const arr = try row.iterator(?[]const u8, 1).alloc(t.arena.allocator());
        try t.expectEqual(3, arr.len);
        try t.expectString("hello", arr[0].?);
        try t.expectEqual(null, arr[1]);
        try t.expectEqual(null, arr[2]);
    }
}

test "PG: binary wrapper" {
    try t.requireFixture();
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();

    _ = try c.exec(
        \\ create extension if not exists postgis;
        \\ create table if not exists places (
        \\     id int not null,
        \\     location geography not null
        \\ );
    , .{});

    const data = lib.Binary{
        .data = &.{ 1, 1, 0, 0, 32, 230, 16, 0, 0, 43, 107, 238, 243, 22, 122, 82, 192, 60, 20, 204, 226, 238, 89, 68, 64 },
    };
    var row = (try c.rowUnsafe("select $1::geography", .{data})).?;
    defer row.deinit() catch {};
    try t.expectString(data.data, row.get([]const u8, 0));
}

test "PG: isUnique" {
    defer t.reset();

    var c = t.connect(.{});
    defer c.deinit();

    {
        try t.expectError(error.PG, c.exec("insert into all_types (id, id) values ($1)", .{ 999, null }));
        try t.expectEqual(false, c.err.?.isUnique());
    }

    {
        _ = try c.exec("insert into all_types (id) values ($1)", .{999});
        _ = try t.expectError(error.PG, c.exec("insert into all_types (id) values ($1)", .{999}));
        try t.expectEqual(true, c.err.?.isUnique());
    }

    {
        // can still use the connection after the error
        _ = try t.expectError(error.PG, c.row("insert into all_types (id) values ($1) returning id", .{999}));
        try t.expectEqual(true, c.err.?.isUnique());
    }
}

test "PG: large read" {
    var c = t.connect(.{ .read_buffer = 500 });
    defer c.deinit();

    {
        // want this to be larger than our read_buffer
        var rows = try c.query("select $1::text", .{repeat("!", 1000)});
        defer rows.deinit();

        const row = (try rows.nextUnsafe()).?;
        try t.expectString(repeat("!", 1000), row.get([]u8, 0));
        try t.expectEqual(null, try rows.next());
    }

    {
        // with a row
        var row = (try c.rowUnsafe("select $1::text", .{repeat("z", 1000)})).?;
        defer row.deinit() catch {};
        try t.expectString(repeat("z", 1000), row.get([]u8, 0));
    }
}

test "Conn: dynamic buffer freed on error" {
    var c = t.connect(.{ .read_buffer = 100 });
    defer c.deinit();

    var rows = try c.query("select $1::text", .{repeat("!", 200)});
    defer rows.deinit();

    const row = (try rows.nextUnsafe()).?;
    try t.expectString(repeat("!", 200), row.get([]u8, 0));

    // we end here, simulating the app returning an error. This causes
    // rows.deinit() and c.deinit() to be called prematurely (from
    // the point of view of our internal state). Specifically, conn.reader.endFlow
    // isn't called.
}

test "PG: Record" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        var row = (try c.rowUnsafe("select row(9001, 'hello'::text)", .{})).?;
        defer row.deinit() catch {};

        var record = row.record(0);
        try t.expectEqual(2, record.number_of_columns);
        try t.expectEqual(9001, record.next(i32));
        try t.expectString("hello", record.next([]const u8));
    }

    {
        var row = (try c.rowUnsafe("select row(null)", .{})).?;
        defer row.deinit() catch {};

        var record = row.record(0);
        try t.expectEqual(1, record.number_of_columns);
        try t.expectEqual(null, record.next(?i32));
    }
}

test "Conn: application_name" {
    try t.requireFixture();
    var conn = try Conn.open(t.allocator, .{});
    defer conn.deinit();
    try conn.auth(.{
        .username = "pgz_user_clear",
        .password = "pgz_user_clear_pw",
        .database = "postgres",
        .application_name = "pg_zig_test",
    });

    var row = (try conn.rowUnsafe("show application_name", .{})) orelse unreachable;
    defer row.deinit() catch {};

    try t.expectString("pg_zig_test", row.get([]const u8, 0));
}

test "PG: bind strictness" {
    var c = t.connect(.{});
    defer c.deinit();
    try t.expectError(error.BindWrongType, c.row("select $1", .{100}));
    try t.expectError(error.BindWrongType, c.row("select $1", .{10.2}));
    try t.expectError(error.BindWrongType, c.row("select $1", .{true}));

    try t.expectError(error.BindWrongType, c.row("select $1", .{@as(i32, 100)}));
    try t.expectError(error.BindWrongType, c.row("select $1", .{@as(f32, 10.2)}));

    // conn is still usable
    try t.expectEqual(4, t.scalar(&c, "select 4"));
}

test "PG: eager error" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        // Some errors happen when the prepared statement is executed
        try t.expectError(error.PG, c.query("select * from invalid", .{}));
        try t.expectString("relation \"invalid\" does not exist", c.err.?.message);
    }

    {
        // some errors only happen when the result is read
        try c.begin();
        defer c.rollback() catch {};
        const sql = "create temp table test1 (id int) on commit drop";
        _ = try c.exec(sql, .{});
        try t.expectError(error.PG, c.query(sql, .{}));
    }
}

// https://github.com/karlseguin/pg.zig/issues/44
test "PG: eager error conn state" {
    var pool = try lib.Pool.init(t.allocator, .{ .size = 1, .auth = t.authOpts(.{}) });
    defer pool.deinit();

    {
        var c = try pool.acquire();
        const c_lease = c.lease();
        // unreachable: this scope is the checkout's only holder, so its lease is current.
        defer c.release(c_lease) catch unreachable;

        // duplicate it
        _ = try c.exec("insert into all_types (id) values ($1)", .{2000});
        try t.expectError(error.PG, c.exec("insert into all_types (id) values ($1)", .{2000}));
    }

    {
        // only 1 connection in our pool, so the fact that the above fails and
        // this one succeeds, means we're properly handling the failure
        var c = try pool.acquire();
        const c_lease = c.lease();
        // unreachable: this scope is the checkout's only holder, so its lease is current.
        defer c.release(c_lease) catch unreachable;
        _ = try c.exec("insert into all_types (id) values ($1)", .{2001});
    }
}

// https://github.com/karlseguin/pg.zig/issues/45
test "PG: rollback during error" {
    var pool = try lib.Pool.init(t.allocator, .{ .size = 1, .auth = t.authOpts(.{}) });
    defer pool.deinit();

    _ = try pool.exec("truncate table all_types", .{});

    {
        var c = try pool.acquire();
        const c_lease = c.lease();
        // unreachable: this scope is the checkout's only holder, so its lease is current.
        defer c.release(c_lease) catch unreachable;

        try c.begin();
        // duplicate it
        _ = try c.exec("insert into all_types (id) values ($1)", .{3000});
        try t.expectError(error.PG, c.exec("insert into all_types (id) values ($1)", .{3000}));
        try c.rollback();
    }

    {
        // only 1 connection in our pool, so the fact that the above fails and
        // this one succeeds, means we're properly handling the failure
        var c = try pool.acquire();
        const c_lease = c.lease();
        // unreachable: this scope is the checkout's only holder, so its lease is current.
        defer c.release(c_lease) catch unreachable;
        _ = try c.exec("insert into all_types (id) values ($1)", .{3001});
    }

    var result = try pool.query("select id from all_types order by id", .{});
    defer result.deinit();

    try t.expectEqual(3001, (try result.next()).?.get(i32, 0));
    try t.expectEqual(null, (try result.next()));
}

test "PG: cached query" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        var result = try c.queryOpts("select $1::int as id, $2::text as name", .{ 1, "leto" }, .{ .cache_name = "c1", .column_names = false });
        try t.expectEqual(0, result.column_names.len);
        const row = (try result.nextUnsafe()) orelse unreachable;
        try t.expectEqual(1, row.get(i32, 0));
        try t.expectString("leto", row.get([]u8, 1));

        try t.expectEqual(null, try result.next());
        result.deinit();
    }

    {
        var result = try c.queryOpts("slc", .{ 2, "ghanima" }, .{ .cache_name = "c1", .column_names = false });
        try t.expectEqual(0, result.column_names.len);
        const row = (try result.nextUnsafe()) orelse unreachable;
        try t.expectEqual(2, row.get(i32, 0));
        try t.expectString("ghanima", row.get([]u8, 1));

        try t.expectEqual(null, try result.next());
        result.deinit();
    }

    try c.deallocate("c1");

    {
        try t.expectError(error.PG, c.queryOpts("slc", .{ 2, "ghanima" }, .{ .cache_name = "c1" }));
        try t.expectEqual(true, std.mem.find(u8, c.err.?.message, "syntax error at or near \"slc\"") != null);
    }
}

test "PG: cached query with column names" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        var result = try c.queryOpts("select $1::int as id, $2::text as name", .{ 1, "leto" }, .{ .cache_name = "c2", .column_names = true });
        try t.expectEqual(2, result.column_names.len);
        try t.expectString("id", result.column_names[0]);
        try t.expectString("name", result.column_names[1]);

        const row = (try result.nextUnsafe()) orelse unreachable;
        try t.expectEqual(1, row.get(i32, 0));
        try t.expectString("leto", row.get([]u8, 1));

        try t.expectEqual(null, try result.next());
        result.deinit();
    }

    {
        var result = try c.queryOpts("", .{ 2, "ghanima" }, .{ .cache_name = "c2", .column_names = true });
        try t.expectEqual(2, result.column_names.len);
        try t.expectString("id", result.column_names[0]);
        try t.expectString("name", result.column_names[1]);

        const row = (try result.nextUnsafe()) orelse unreachable;
        try t.expectEqual(2, row.get(i32, 0));
        try t.expectString("ghanima", row.get([]u8, 1));

        try t.expectEqual(null, try result.next());
        result.deinit();
    }
}

fn expectNumeric(numeric: types.Numeric, expected: []const u8) !void {
    // bounded: test scaffolding holding the decimal form of one NUMERIC, and bufPrint refuses
    // rather than overruns.
    var str_buf: [50]u8 = undefined;
    try t.expectString(expected, try numeric.toString(&str_buf));

    const a = try t.allocator.alloc(u8, numeric.estimatedStringLen());
    defer t.allocator.free(a);
    try t.expectString(expected, try numeric.toString(a));

    if (std.mem.eql(u8, expected, "nan")) {
        try t.expectEqual(true, std.math.isNan(numeric.toFloat()));
    } else if (std.mem.eql(u8, expected, "inf")) {
        try t.expectEqual(true, std.math.isInf(numeric.toFloat()));
    } else if (std.mem.eql(u8, expected, "-inf")) {
        try t.expectEqual(true, std.math.isNegativeInf(numeric.toFloat()));
    } else {
        try t.expectDelta(try std.fmt.parseFloat(f64, expected), numeric.toFloat(), 0.000001);
    }
}

const DummyStruct = struct {
    id: i32,
    name: []const u8,
};

const DummyEnum = enum {
    val1,
    val2,
};
