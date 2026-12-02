//! Query cancellation: PostgreSQL's CancelRequest, sent the way libpq 17+
//! sends it (https://www.postgresql.org/docs/current/protocol-flow.html#PROTOCOL-FLOW-CANCELING-REQUESTS).
//!
//! A session's server process is cancelled from OUTSIDE the session: a new
//! connection to the same server, carrying the process id and secret key the
//! session was given at startup (BackendKeyData), and nothing else. The server
//! signals the process, which abandons the statement it is running with SQLSTATE
//! 57014, and closes the cancel connection.
//!
//! * The key: a 4-byte process id and a secret of 4 bytes (protocol 3.0) up to
//!   256 bytes (protocol 3.2, PostgreSQL 18). A BackendKeyData outside that
//!   range is refused by name (`BackendKeyDataInvalid`); the key is held in a
//!   fixed buffer of exactly the most the protocol allows.
//! * Where: the address the session's socket is connected to (`getpeername`
//!   at connect time) or its Unix-domain socket -- never the host name again,
//!   which could resolve elsewhere, and never another host of a list.
//! * How: over TLS when the session is (the same TLS context, so the same
//!   verification, client certificate and SNI, by the same negotiation --
//!   SSLRequest or direct), in clear text when it is not, as libpq 17's
//!   encrypted cancel does. Under one deadline: the connect budget of the pool
//!   the session belongs to.
//! * Done: when the server closes the cancel connection, which it does after
//!   it has signalled the process. Until then the session's connection is not
//!   handed to anything else (`Record`), so a cancel that arrives after its
//!   statement finished lands on a process that is idle -- which PostgreSQL
//!   ignores -- and never on the NEXT statement the connection runs: libpq's
//!   known race, closed here by ordering.
//!
//! What may be cancelled is one OPERATION: a native call a thread makes on
//! behalf of an awaiting task (`beginOp` .. `endOp`). The thread's `Record`
//! says which connection that operation has in flight; `cancel(token)` from
//! any thread sends the request for it, or -- when the operation has no
//! statement in flight yet -- refuses the next statement it starts.
//!
//! A statement can take more than one round trip: a first run is Parse +
//! Describe + Sync, then Bind + Execute + Sync, and between the two the
//! connection may ask its pool's catalogue about a result type on a
//! connection of its own (a whole connect). Between rounds the server process
//! is idle, and PostgreSQL drops a cancel that reaches an idle process -- the
//! request was sent, and the statement then ran to its end. So a cancel sent
//! while the statement is in flight is remembered (`Record.sent`), and the
//! statement's next round is refused instead of written
//! (`beforeNextRound`): a cancel that took effect ended the statement with
//! the server's 57014 before any next round. Inside a transaction block that
//! 57014 would also have aborted the transaction, so the refusal makes the
//! server fail it the same way (`Conn.failTransactionAfterRefusedRound`): a
//! COMMIT after it rolls back, never committing what earlier rounds did.
const std = @import("std");
const lib = @import("lib.zig");
const compat = @import("pg.zig");
const blocking = compat.blocking;
const tls = @import("tls.zig");
const stream_mod = @import("stream.zig");
const gss = @import("gss.zig");

const Allocator = std.mem.Allocator;

/// The longest secret key PostgreSQL may send (protocol 3.2).
pub const MAX_KEY_LEN: usize = 256;
/// The shortest (protocol 3.0's fixed 4 bytes).
pub const MIN_KEY_LEN: usize = 4;
/// The CancelRequest code (1234 << 16 | 5678).
pub const CANCEL_REQUEST_CODE: i32 = 80877102;

/// A session's cancel key, as its BackendKeyData gave it.
pub const Key = struct {
    pid: i32 = 0,
    len: u16 = 0,
    // bounded: MAX_KEY_LEN, the most the protocol allows; `parse` refuses
    // anything longer before copying.
    bytes: [MAX_KEY_LEN]u8 = undefined,

    pub fn present(self: *const Key) bool {
        return self.len > 0;
    }

    pub fn secret(self: *const Key) []const u8 {
        return self.bytes[0..self.len];
    }

    /// A BackendKeyData body: the process id, then the secret key.
    pub fn parse(data: []const u8) error{BackendKeyDataInvalid}!Key {
        if (data.len < 4 + MIN_KEY_LEN or data.len > 4 + MAX_KEY_LEN) return error.BackendKeyDataInvalid;
        var key: Key = .{ .pid = std.mem.readInt(i32, data[0..4], .big) };
        const secret_bytes = data[4..];
        // bounded: the length check above keeps the secret within MAX_KEY_LEN.
        @memcpy(key.bytes[0..secret_bytes.len], secret_bytes);
        // checked: at most MAX_KEY_LEN (256), which fits u16.
        key.len = @intCast(secret_bytes.len);
        return key;
    }
};

/// Where a session's socket is connected.
pub const Address = union(enum) {
    none,
    inet: Inet,
    unix: Unix,

    pub const Inet = struct {
        storage: std.c.sockaddr.storage = undefined,
        len: std.c.socklen_t = 0,
    };

    pub const Unix = struct {
        // bounded: UNIX_PATH_MAX, what the connect path refuses a longer
        // socket directory past.
        dir: [stream_mod.UNIX_PATH_MAX]u8 = undefined,
        dir_len: usize = 0,
        port: u16 = 0,
    };

    /// The peer of connected TCP socket `fd`, or `.none` if the kernel will
    /// not say.
    pub fn ofSocket(fd: std.posix.socket_t) Address {
        var inet: Inet = .{};
        inet.len = @sizeOf(std.c.sockaddr.storage);
        if (std.c.getpeername(fd, @ptrCast(&inet.storage), &inet.len) != 0) return .none;
        return .{ .inet = inet };
    }

    /// The Unix-domain socket `dir`/.s.PGSQL.`port`.
    pub fn ofUnix(dir: []const u8, port: u16) Address {
        var u: Unix = .{ .port = port };
        if (dir.len > u.dir.len) return .none;
        // bounded: the line above refuses a directory longer than the buffer.
        @memcpy(u.dir[0..dir.len], dir);
        u.dir_len = dir.len;
        return .{ .unix = u };
    }
};

/// Most bytes of the name TLS verifies (the connect path refuses a host at or
/// past 256 bytes).
pub const MAX_TLS_NAME: usize = 256;

/// Everything one CancelRequest needs, copied out of the session it cancels so
/// sending it never touches the connection.
pub const Target = struct {
    key: Key = .{},
    addr: Address = .none,
    /// The TLS context source of the session's pool, when the session is
    /// encrypted; null for a clear-text session.
    tls_source: ?*tls.Source = null,
    // bounded: MAX_TLS_NAME; `setTlsName` refuses a longer name.
    tls_name: [MAX_TLS_NAME]u8 = undefined,
    tls_name_len: usize = 0,
    budget_ms: u32 = 10_000,
    /// The GSSAPI library when the session is GSS-encrypted (its cancel is
    /// sent GSS-encrypted to the same principal); null otherwise.
    gss_api: ?*const gss.Api = null,
    gss_delegation: bool = false,
    // bounded: gss.MAX_SRVNAME_LEN; the URL parser refuses a longer krbsrvname
    // and `setGss` refuses one past this buffer.
    gss_srvname: [gss.MAX_SRVNAME_LEN]u8 = undefined,
    gss_srvname_len: usize = 0,
    // bounded: MAX_TLS_NAME; the connect path refuses a host at or past 256
    // bytes, and `setGss` refuses one past this buffer.
    gss_host: [MAX_TLS_NAME]u8 = undefined,
    gss_host_len: usize = 0,

    pub fn tlsName(self: *const Target) []const u8 {
        return self.tls_name[0..self.tls_name_len];
    }

    /// Send this target's cancel GSS-encrypted, as its session is, toward
    /// `cfg.srvname`@`host`. A name past the buffers leaves it unset (the
    /// session could not have been made with it).
    pub fn setGss(self: *Target, api: *const gss.Api, cfg: gss.Config, host: []const u8) void {
        if (cfg.srvname.len > self.gss_srvname.len or host.len > self.gss_host.len) return;
        // bounded: both lengths checked against their buffers on the line above.
        @memcpy(self.gss_srvname[0..cfg.srvname.len], cfg.srvname);
        self.gss_srvname_len = cfg.srvname.len;
        @memcpy(self.gss_host[0..host.len], host);
        self.gss_host_len = host.len;
        self.gss_delegation = cfg.delegation;
        self.gss_api = api;
    }

    pub fn setTlsName(self: *Target, name: []const u8) void {
        const n = @min(name.len, self.tls_name.len);
        // bounded: clipped to the buffer; a name that long was refused before
        // any session could be made with it.
        @memcpy(self.tls_name[0..n], name[0..n]);
        self.tls_name_len = n;
    }
};

/// Test seam: while nonzero, a cancel that has decided to send waits this many
/// milliseconds first, holding its record -- standing in for a cancel that is
/// slower than the statement it cancels. Zero in every real process.
pub var test_hold_ms: std.atomic.Value(u32) = .init(0);

/// Send `target`'s CancelRequest and wait for the server to close the cancel
/// connection, by the target's budget.
pub fn send(allocator: Allocator, target: *const Target) anyerror!void {
    if (!target.key.present()) return error.CancelKeyMissing;
    const deadline_ns = compat.nanoTimestamp() + @as(i128, target.budget_ms) * std.time.ns_per_ms;
    var stream: stream_mod.Stream = switch (target.addr) {
        .none => return error.CancelAddressUnknown,
        .inet => |*inet| .{ .socket = try stream_mod.connectAddress(&inet.storage, inet.len, deadline_ns) },
        .unix => |*u| .{ .socket = try stream_mod.connectUnixDir(u.dir[0..u.dir_len], u.port, deadline_ns) },
    };
    defer stream.closeWith(allocator);
    if (target.gss_api) |api| {
        const cfg: gss.Config = .{
            .enc_mode = .require,
            .srvname = target.gss_srvname[0..target.gss_srvname_len],
            .delegation = target.gss_delegation,
        };
        if (try stream.startGss(allocator, api, cfg, target.gss_host[0..target.gss_host_len], deadline_ns) == .refused) {
            return error.GssRefusedByServer;
        }
    } else if (target.tls_source) |source| {
        const negotiate = source.cfg.negotiation == .postgres;
        if (try stream.startTls(allocator, source, target.tlsName(), negotiate, deadline_ns) == .refused) {
            return error.TlsRefusedByServer;
        }
    }
    // bounded: the 12-byte header and a secret of at most MAX_KEY_LEN.
    var msg: [12 + MAX_KEY_LEN]u8 = undefined;
    const secret = target.key.secret();
    const len = 12 + secret.len;
    // checked: at most 12 + 256, which fits i32.
    std.mem.writeInt(i32, msg[0..4], @intCast(len), .big);
    std.mem.writeInt(i32, msg[4..8], CANCEL_REQUEST_CODE, .big);
    std.mem.writeInt(i32, msg[8..12], target.key.pid, .big);
    @memcpy(msg[12..len], secret);
    try stream.writeAll(msg[0..len]);
    awaitClose(&stream, deadline_ns);
}

/// Read until the server closes the cancel connection (it sends nothing), or
/// the deadline passes. Every outcome ends the wait: a closed stream is the
/// server's acknowledgement, and an error or the deadline leaves nothing more
/// to wait for.
fn awaitClose(stream: *stream_mod.Stream, deadline_ns: i128) void {
    // bounded: a scratch buffer for bytes the server is not expected to send.
    var scratch: [64]u8 = undefined;
    while (true) {
        const left_ns = deadline_ns - compat.nanoTimestamp();
        if (left_ns <= 0) return;
        // bounded: what is left of a deadline at most a u32 of milliseconds
        // away (the target's budget_ms), in microseconds.
        const left_us: i64 = @intCast(@max(@divTrunc(left_ns, std.time.ns_per_us), 1));
        // bounded: left_us / 1e6 is at most a u32 of milliseconds in seconds,
        // far inside the timeval's seconds field.
        const sec: @FieldType(std.posix.timeval, "sec") = @intCast(@divTrunc(left_us, std.time.us_per_s));
        // bounded: a remainder modulo one million, inside every platform's
        // microseconds field.
        const usec: @FieldType(std.posix.timeval, "usec") = @intCast(@mod(left_us, std.time.us_per_s));
        const timeval = std.mem.toBytes(std.posix.timeval{ .sec = sec, .usec = usec });
        stream_mod.setRcvTimeout(stream.socket, &timeval) catch return;
        const n = stream.read(&scratch) catch |err| switch (err) {
            error.SocketTimedOut, error.Interrupted => continue,
            else => return,
        };
        if (n == 0) return;
    }
}

// ── cancellable operations ───────────────────────────────────────────────

/// Most threads that ever run a cancellable operation. One record per thread,
/// kept for the thread's life (threads live for the serve); the operations are
/// run by the database offloaders' threads, a few per loop.
pub const MAX_RECORDS: usize = 8192;

/// One thread's cancellable operation: which one it is (`seq`), and the
/// session its current statement is on.
pub const Record = struct {
    mutex: compat.Mutex = .{},
    index: u32,
    /// The operation's number; a token names one operation of this record.
    seq: u32 = 0,
    /// A statement of the operation is on a connection (`target` is filled).
    in_flight: bool = false,
    /// A cancel was asked for while no statement was in flight: the next
    /// statement the operation starts is refused, once.
    pending: bool = false,
    /// A CancelRequest for the statement in flight was sent (the server has
    /// signalled its process): the statement's next round is refused
    /// (`beforeNextRound`).
    sent: bool = false,
    /// The connection the statement in flight runs on; only its rounds are
    /// refused, never those of a connection the statement opens beside it
    /// (the catalogue's).
    conn: ?*const lib.Conn = null,
    target: Target = .{},
};

// bounded: MAX_RECORDS slots, written once each (by the thread that claims it).
var records: [MAX_RECORDS]std.atomic.Value(?*Record) = @splat(.init(null));
var record_count: std.atomic.Value(u32) = .init(0);

threadlocal var mine: ?*Record = null;
threadlocal var bound: ?*Record = null;

/// What the counters say (`_db_cancel_stats`).
pub const Stats = struct {
    sent: u64,
    pending: u64,
    finished: u64,
    failed: u64,
    refused_statements: u64,
    refused_rounds: u64,
    waited_for_cancel: u64,
    records_exhausted: u64,
};

var stat_sent: std.atomic.Value(u64) = .init(0);
var stat_pending: std.atomic.Value(u64) = .init(0);
var stat_finished: std.atomic.Value(u64) = .init(0);
var stat_failed: std.atomic.Value(u64) = .init(0);
var stat_refused: std.atomic.Value(u64) = .init(0);
var stat_refused_rounds: std.atomic.Value(u64) = .init(0);
var stat_waited: std.atomic.Value(u64) = .init(0);
var stat_exhausted: std.atomic.Value(u64) = .init(0);

pub fn stats() Stats {
    return .{
        .sent = stat_sent.load(.monotonic),
        .pending = stat_pending.load(.monotonic),
        .finished = stat_finished.load(.monotonic),
        .failed = stat_failed.load(.monotonic),
        .refused_statements = stat_refused.load(.monotonic),
        .refused_rounds = stat_refused_rounds.load(.monotonic),
        .waited_for_cancel = stat_waited.load(.monotonic),
        .records_exhausted = stat_exhausted.load(.monotonic),
    };
}

fn ownRecord() ?*Record {
    if (mine) |r| return r;
    const index = record_count.fetchAdd(1, .monotonic);
    if (index >= MAX_RECORDS) {
        _ = stat_exhausted.fetchAdd(1, .monotonic);
        return null;
    }
    const r = std.heap.c_allocator.create(Record) catch return null;
    r.* = .{ .index = index };
    records[index].store(r, .release);
    mine = r;
    return r;
}

/// Lock `r` inside a blocking section begun first (blocking.zig's rule): the
/// holder may be sending a cancel, which takes as long as a connect.
fn lockRecord(r: *Record, waited: *bool) blocking.Section {
    const section = blocking.begin();
    if (std.c.pthread_mutex_trylock(&r.mutex.inner) != .SUCCESS) {
        waited.* = true;
        r.mutex.lock();
    }
    return section;
}

/// Start a cancellable operation on this thread; the token `cancel` takes, or
/// 0 when this thread can have no record (MAX_RECORDS threads already have).
pub fn beginOp() u64 {
    const r = ownRecord() orelse return 0;
    var waited = false;
    const section = lockRecord(r, &waited);
    r.seq +%= 1;
    r.in_flight = false;
    r.pending = false;
    r.sent = false;
    r.conn = null;
    const seq = r.seq;
    r.mutex.unlock();
    section.end();
    bound = r;
    return (@as(u64, r.index) + 1) << 32 | seq;
}

/// End this thread's cancellable operation: a cancel for it after this finds
/// it finished. Waits for a cancel being sent for it to be resolved.
pub fn endOp() void {
    const r = bound orelse return;
    bound = null;
    var waited = false;
    const section = lockRecord(r, &waited);
    r.seq +%= 1;
    r.in_flight = false;
    r.pending = false;
    r.sent = false;
    r.conn = null;
    r.mutex.unlock();
    section.end();
    if (waited) _ = stat_waited.fetchAdd(1, .monotonic);
}

/// A statement of this thread's operation is about to run on `conn`. Refused
/// (`error.QueryCanceled`) when a cancel was asked for before it started;
/// otherwise `conn`'s cancel target is recorded until `statementEnds`.
pub fn statementBegins(conn: *const lib.Conn) error{QueryCanceled}!void {
    const r = bound orelse return;
    var waited = false;
    const section = lockRecord(r, &waited);
    defer section.end();
    defer r.mutex.unlock();
    if (r.pending) {
        r.pending = false;
        _ = stat_refused.fetchAdd(1, .monotonic);
        return error.QueryCanceled;
    }
    conn.fillCancelTarget(&r.target);
    r.in_flight = r.target.key.present();
    r.sent = false;
    r.conn = conn;
}

/// The statement in flight on `conn` is about to write its next round (the
/// Bind + Execute after its Parse round, a batch after the one before), the
/// connection idle in between. Refused (`error.QueryCanceled`, the reason in
/// the bind-failure record the error is reported from) when a CancelRequest
/// for the statement was sent: the server process was idle or the statement
/// would already have ended in 57014, and an idle process drops the request.
/// Waits for a cancel being sent to be resolved first, so one that has
/// decided to send is either refused here or reaches the round it signals.
pub fn beforeNextRound(conn: *const lib.Conn) error{QueryCanceled}!void {
    const r = bound orelse return;
    var waited = false;
    const section = lockRecord(r, &waited);
    defer section.end();
    defer r.mutex.unlock();
    if (!r.sent or r.conn != conn) return;
    r.sent = false;
    _ = stat_refused_rounds.fetchAdd(1, .monotonic);
    // The reason the error is reported with (`refuseBind` keeps the sentence;
    // the error name, recorded first, is what gives it SQLSTATE 57014).
    lib.types.noteFailure(error.QueryCanceled);
    return switch (lib.types.refuseBind(
        "canceling statement due to user request: the cancel reached the server between the statement's round trips, so its next round was not sent",
        .{},
    )) {
        error.BindRefused => error.QueryCanceled,
    };
}

/// The statement `statementBegins` recorded is over and its connection is
/// about to be handed on: waits, first, for a cancel being sent for it to be
/// resolved, so the request cannot reach whatever the connection runs next.
pub fn statementEnds() void {
    const r = bound orelse return;
    var waited = false;
    const section = lockRecord(r, &waited);
    r.in_flight = false;
    r.sent = false;
    r.conn = null;
    r.mutex.unlock();
    section.end();
    if (waited) _ = stat_waited.fetchAdd(1, .monotonic);
}

pub const Outcome = enum {
    /// The CancelRequest was sent and the server closed the connection.
    sent,
    /// No statement was in flight: the operation's next one is refused.
    pending,
    /// The operation the token names is over.
    finished,
};

/// Cancel the operation `token` names (from any thread).
pub fn cancel(allocator: Allocator, token: u64) anyerror!Outcome {
    const index_plus_one = token >> 32;
    if (index_plus_one == 0 or index_plus_one > MAX_RECORDS) return .finished;
    // checked: below MAX_RECORDS by the line above.
    const r = records[@intCast(index_plus_one - 1)].load(.acquire) orelse return .finished;
    // checked: the low 32 bits.
    const seq: u32 = @truncate(token);
    var waited = false;
    const section = lockRecord(r, &waited);
    defer section.end();
    defer r.mutex.unlock();
    if (r.seq != seq) {
        _ = stat_finished.fetchAdd(1, .monotonic);
        return .finished;
    }
    if (!r.in_flight) {
        r.pending = true;
        _ = stat_pending.fetchAdd(1, .monotonic);
        return .pending;
    }
    const hold = test_hold_ms.load(.acquire);
    if (hold > 0) compat.sleep(@as(u64, hold) * std.time.ns_per_ms);
    send(allocator, &r.target) catch |err| {
        _ = stat_failed.fetchAdd(1, .monotonic);
        return err;
    };
    // One request per statement: a second cancel of the same statement finds
    // nothing in flight and refuses the operation's next statement instead.
    // The statement's next round, if it has one, is refused (`beforeNextRound`).
    r.in_flight = false;
    r.sent = true;
    _ = stat_sent.fetchAdd(1, .monotonic);
    return .sent;
}

test "cancel: a BackendKeyData key of 4 to 256 bytes is kept, one past either bound is refused" {
    // bounded: the largest body the protocol allows, one over it, and one under the least.
    var body: [4 + MAX_KEY_LEN + 1]u8 = undefined;
    std.mem.writeInt(i32, body[0..4], 4242, .big);
    for (body[4..], 0..) |*b, i| b.* = @truncate(i);
    const longest = try Key.parse(body[0 .. 4 + MAX_KEY_LEN]);
    try std.testing.expectEqual(@as(i32, 4242), longest.pid);
    try std.testing.expectEqual(@as(u16, MAX_KEY_LEN), longest.len);
    try std.testing.expectEqualSlices(u8, body[4 .. 4 + MAX_KEY_LEN], longest.secret());
    const shortest = try Key.parse(body[0 .. 4 + MIN_KEY_LEN]);
    try std.testing.expectEqual(@as(u16, MIN_KEY_LEN), shortest.len);
    try std.testing.expectError(error.BackendKeyDataInvalid, Key.parse(body[0 .. 4 + MAX_KEY_LEN + 1]));
    try std.testing.expectError(error.BackendKeyDataInvalid, Key.parse(body[0 .. 4 + MIN_KEY_LEN - 1]));
    try std.testing.expectError(error.BackendKeyDataInvalid, Key.parse(body[0..0]));
}

test "cancel: a token for a finished operation finds it finished" {
    const token = beginOp();
    try std.testing.expect(token != 0);
    endOp();
    try std.testing.expectEqual(Outcome.finished, try cancel(std.testing.allocator, token));
    try std.testing.expectEqual(Outcome.finished, try cancel(std.testing.allocator, 0));
}

test "cancel: a cancel before any statement refuses the next one, once" {
    const token = beginOp();
    defer endOp();
    try std.testing.expectEqual(Outcome.pending, try cancel(std.testing.allocator, token));
    const r = bound.?;
    try std.testing.expect(r.pending);
}

test "cancel: a sent cancel refuses its statement's next round on that connection, once" {
    _ = beginOp();
    defer endOp();
    const r = bound.?;
    // Stand-ins compared by address only; neither is dereferenced.
    const statement_conn: *const lib.Conn = @ptrFromInt(0x10000);
    const beside_conn: *const lib.Conn = @ptrFromInt(0x20000);
    try beforeNextRound(statement_conn);
    r.conn = statement_conn;
    r.sent = true;
    try beforeNextRound(beside_conn);
    try std.testing.expectError(error.QueryCanceled, beforeNextRound(statement_conn));
    lib.types.clearBindFailure();
    try beforeNextRound(statement_conn);
    r.sent = true;
    statementEnds();
    try beforeNextRound(statement_conn);
}
