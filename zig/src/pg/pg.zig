const std = @import("std");
const lib = @import("lib.zig");

/// Blocking sections — every wait this driver makes releases what the waiting
/// thread holds (see blocking.zig).
pub const blocking = @import("blocking.zig");

// ── Locks, clock and sleep without an Io (std's are std.Io since 0.16) ──
pub const Mutex = struct {
    inner: std.c.pthread_mutex_t = std.c.PTHREAD_MUTEX_INITIALIZER,
    pub fn lock(self: *Mutex) void {
        _ = std.c.pthread_mutex_lock(&self.inner);
    }
    pub fn unlock(self: *Mutex) void {
        _ = std.c.pthread_mutex_unlock(&self.inner);
    }
};

pub const Condition = struct {
    inner: std.c.pthread_cond_t = std.c.PTHREAD_COND_INITIALIZER,

    pub fn signal(self: *Condition) void {
        _ = std.c.pthread_cond_signal(&self.inner);
    }
    pub fn broadcast(self: *Condition) void {
        _ = std.c.pthread_cond_broadcast(&self.inner);
    }
    /// Called inside a blocking section begun BEFORE `mutex` was taken (see
    /// blocking.zig): taking the thread back while holding a lock can deadlock.
    pub fn wait(self: *Condition, mutex: *Mutex) void {
        blocking.assertReleased();
        _ = std.c.pthread_cond_wait(&self.inner, &mutex.inner);
    }
    /// As `wait`: inside a blocking section begun before `mutex` was taken.
    pub fn timedWait(self: *Condition, mutex: *Mutex, timeout_ns: u64) error{Timeout}!void {
        blocking.assertReleased();
        var ts: std.c.timespec = undefined;
        _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
        // bounded: every caller passes a pool or query timeout in nanoseconds,
        // so the whole-second part is a handful of seconds at most.
        ts.sec += @intCast(timeout_ns / std.time.ns_per_s);
        // bounded: a remainder modulo one second is 0..999_999_999.
        ts.nsec += @intCast(timeout_ns % std.time.ns_per_s);
        if (ts.nsec >= std.time.ns_per_s) {
            ts.sec += 1;
            ts.nsec -= std.time.ns_per_s;
        }
        const rc = std.c.pthread_cond_timedwait(&self.inner, &mutex.inner, &ts);
        if (rc != .SUCCESS) return error.Timeout;
    }
};
pub fn nanoTimestamp() i128 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
    return @as(i128, ts.sec) * std.time.ns_per_s + ts.nsec;
}

pub fn sleep(ns: u64) void {
    const section = blocking.begin();
    defer section.end();
    var ts: std.c.timespec = .{
        // checked: ns is a u64 of nanoseconds, so ns / 1e9 is at most about 1.8e10 seconds -
        // far inside the timespec field.
        .sec = @intCast(ns / std.time.ns_per_s),
        // checked: a remainder modulo 1e9 is in [0, 999999999].
        .nsec = @intCast(ns % std.time.ns_per_s),
    };
    _ = std.c.nanosleep(&ts, &ts);
}

pub fn timestamp() i64 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
    return @intCast(ts.sec);
}

pub const Row = lib.Row;
pub const Conn = lib.Conn;
pub const Pool = lib.Pool;
pub const pool = lib.pool;
pub const Stmt = lib.Stmt;
pub const Result = lib.Result;
pub const Iterator = lib.Iterator;
pub const QueryRow = lib.QueryRow;
pub const Mapper = lib.Mapper;
pub const Binary = lib.Binary;

pub const Listener = @import("listener.zig").Listener;

pub const types = lib.types;
pub const stream = lib.stream;
pub const Cidr = types.Cidr;
pub const Numeric = types.Numeric;
pub const Vector = types.Vector;
pub const Error = lib.proto.Error;
pub const CommandComplete = lib.proto.CommandComplete;
pub const tls = lib.tls;
pub const gss = lib.gss;
pub const cancel = lib.cancel;
pub const fileio = lib.fileio;
pub const Host = lib.conn.Host;
pub const SessionAttrs = lib.conn.SessionAttrs;
pub const LoadBalance = lib.conn.LoadBalance;
pub const MAX_HOSTS = lib.conn.MAX_HOSTS;
pub const HostOutcomes = lib.conn.HostOutcomes;
pub const takeHostOutcomes = lib.conn.takeHostOutcomes;
/// The driver's process-wide counters and notes (connect failures,
/// replacements, the handshake notes the logger drains).
pub const metrics = lib.metrics;

// bounded: the canonical text form of a UUID is exactly 36 characters, and UUID.toString
// refuses any input that is not the sixteen binary bytes.
pub fn uuidToHex(uuid: []const u8) ![36]u8 {
    return lib.types.UUID.toString(uuid);
}

pub fn writeMetrics(writer: anytype) !void {
    return @import("metrics.zig").write(writer);
}

const t = lib.testing;
test {
    try t.setup();
    std.testing.refAllDecls(@This());
}

test "pg: uuidToHex" {
    try t.expectError(error.InvalidUUID, uuidToHex(&.{ 73, 190, 142, 9, 170, 250, 176, 16, 73, 21 }));

    const s = try uuidToHex(&.{ 183, 204, 40, 47, 236, 67, 73, 190, 142, 9, 170, 250, 176, 16, 73, 21 });
    try t.expectString("b7cc282f-ec43-49be-8e09-aafab0104915", &s);
}
