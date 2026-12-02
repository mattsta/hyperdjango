const m = @import("metrics");
const std = @import("std");
const pg_compat = @import("pg.zig");

// This is an advanced usage of metrics.zig, largely done because we aren't
// using any vectored metrics and thus can do everything at comptime.
var metrics = Metrics{
    .queries = m.Counter(usize).Impl.init("pg_query", .{}),
    .pool_empty = m.Counter(usize).Impl.init("pg_pool_empty", .{}),
    .pool_dirty = m.Counter(usize).Impl.init("pg_pool_dirty", .{}),
    .pool_stale_release = m.Counter(usize).Impl.init("pg_pool_stale_release", .{}),
    .alloc_params = m.Counter(usize).Impl.init("pg_alloc_params", .{}),
    .alloc_columns = m.Counter(usize).Impl.init("pg_alloc_columns", .{}),
    .alloc_reader = m.Counter(usize).Impl.init("pg_alloc_reader", .{}),
};

const Metrics = struct {
    queries: m.Counter(usize).Impl,
    pool_empty: m.Counter(usize).Impl,
    pool_dirty: m.Counter(usize).Impl,
    pool_stale_release: m.Counter(usize).Impl,
    alloc_params: m.Counter(usize).Impl,
    alloc_columns: m.Counter(usize).Impl,
    alloc_reader: m.Counter(usize).Impl,
};

pub fn write(writer: anytype) !void {
    try metrics.queries.write(writer);
    try metrics.pool_empty.write(writer);
    try metrics.pool_dirty.write(writer);
    try metrics.pool_stale_release.write(writer);
    try metrics.alloc_params.write(writer);
    try metrics.alloc_columns.write(writer);
    try metrics.alloc_reader.write(writer);
}

pub fn query() void {
    metrics.queries.incr();
}

pub fn poolEmpty() void {
    metrics.pool_empty.incr();
}

pub fn poolDirty() void {
    metrics.pool_dirty.incr();
}

/// A release refused because its lease was not the checkout's (see
/// `Pool.release`).
pub fn poolStaleRelease() void {
    metrics.pool_stale_release.incr();
}

pub fn allocParams(count: usize) void {
    // this is the # of parameters, not the bytes allocated.
    metrics.alloc_params.incrBy(count);
}

pub fn allocColumns(count: usize) void {
    // this is the # of columns, not the bytes allocated.
    metrics.alloc_columns.incrBy(count);
}

pub fn allocReader(size: usize) void {
    metrics.alloc_reader.incrBy(size);
}

// ── Driver observability: connect failures, replacements, handshake notes ──
//
// Process-wide counters the Python side samples (`_db_driver_stats`) into
// `hyperdjango_db_connect_failures_total{reason}` and
// `hyperdjango_db_connections_replaced_total{reason}`, and a bounded ring of
// the notes a handshake used to print to raw stderr, drained into the
// platform's logger (`_db_take_driver_notes`).

/// Why a connect gave up (its last attempt's error, classified).
pub const ConnectFailure = enum(u8) {
    dns,
    refused,
    timeout,
    tls,
    gss,
    server_refused,
    not_target_session,
    other,

    pub fn text(self: ConnectFailure) []const u8 {
        return @tagName(self);
    }
};

/// Why a pooled connection was closed and a new one opened in its place.
pub const Replacement = enum(u8) {
    broken,
    // The server ended the session while the connection sat idle (a
    // terminated backend, a restart, a failover): found by the check every
    // idle connection gets before it is used.
    server_closed,
    lifetime,
    queries,
    reset_failed,

    pub fn text(self: Replacement) []const u8 {
        return @tagName(self);
    }
};

const connect_failure_count = @typeInfo(ConnectFailure).@"enum".field_names.len;
const replacement_count = @typeInfo(Replacement).@"enum".field_names.len;

var connect_failures: [connect_failure_count]std.atomic.Value(u64) = @splat(.init(0));
var replacements: [replacement_count]std.atomic.Value(u64) = @splat(.init(0));

pub fn connectFailed(reason: ConnectFailure) void {
    _ = connect_failures[@backingInt(reason)].fetchAdd(1, .monotonic);
}

pub fn connectionReplaced(reason: Replacement) void {
    _ = replacements[@backingInt(reason)].fetchAdd(1, .monotonic);
}

pub fn connectFailures(reason: ConnectFailure) u64 {
    return connect_failures[@backingInt(reason)].load(.monotonic);
}

pub fn connectionsReplaced(reason: Replacement) u64 {
    return replacements[@backingInt(reason)].load(.monotonic);
}

/// The most notes the ring holds; older ones are overwritten (and counted
/// as dropped) when nobody drains it.
pub const NOTES_MAX = 64;
/// The longest note kept; a longer one is cut at this many bytes.
pub const NOTE_BYTES = 240;

pub const Note = struct {
    len: u8 = 0,
    // bounded: NOTE_BYTES (240); note() cuts a longer note to it.
    text: [NOTE_BYTES]u8 = undefined,

    pub fn slice(self: *const Note) []const u8 {
        return self.text[0..self.len];
    }
};

const Notes = struct {
    mutex: pg_compat.Mutex = .{},
    // bounded: NOTES_MAX (64) slots; note() overwrites the oldest past it.
    ring: [NOTES_MAX]Note = @splat(.{}),
    head: usize = 0,
    count: usize = 0,
    dropped: u64 = 0,
};

var notes: Notes = .{};

/// Record one note for the logger. Formatted into the slot, cut at
/// NOTE_BYTES; never allocates, never fails.
pub fn note(comptime fmt: []const u8, args: anytype) void {
    var entry: Note = .{};
    // bounded: the text is cut at NOTE_BYTES -- the print writes into the slot and
    // a longer note keeps what fit (the whole slot).
    const written = std.mem.print(&entry.text, fmt, args) catch entry.text[0..];
    // bounded: written is a slice of entry.text, at most NOTE_BYTES (240) long.
    entry.len = @intCast(written.len);
    notes.mutex.lock();
    defer notes.mutex.unlock();
    const slot = (notes.head + notes.count) % NOTES_MAX;
    notes.ring[slot] = entry;
    if (notes.count < NOTES_MAX) {
        notes.count += 1;
    } else {
        notes.head = (notes.head + 1) % NOTES_MAX;
        notes.dropped += 1;
    }
}

/// Move every held note into `out` (oldest first) and return how many, and
/// how many were overwritten unread since the last take.
pub fn takeNotes(out: *[NOTES_MAX]Note) struct { count: usize, dropped: u64 } {
    notes.mutex.lock();
    defer notes.mutex.unlock();
    const n = notes.count;
    for (0..n) |i| out[i] = notes.ring[(notes.head + i) % NOTES_MAX];
    const dropped = notes.dropped;
    notes.head = 0;
    notes.count = 0;
    notes.dropped = 0;
    return .{ .count = n, .dropped = dropped };
}

test "metrics: a note is cut at its bound and the ring keeps the newest" {
    var out: [NOTES_MAX]Note = undefined;
    _ = takeNotes(&out);
    const long: [300]u8 = @splat('x');
    note("{s}", .{&long});
    var taken = takeNotes(&out);
    try std.testing.expectEqual(@as(usize, 1), taken.count);
    try std.testing.expectEqual(@as(usize, NOTE_BYTES), out[0].slice().len);
    for (0..NOTES_MAX + 3) |i| note("n{d}", .{i});
    taken = takeNotes(&out);
    try std.testing.expectEqual(@as(usize, NOTES_MAX), taken.count);
    try std.testing.expectEqual(@as(u64, 3), taken.dropped);
    try std.testing.expectEqualStrings("n3", out[0].slice());
}

test "metrics: connect failures and replacements count by reason" {
    const before = connectFailures(.dns);
    connectFailed(.dns);
    try std.testing.expectEqual(before + 1, connectFailures(.dns));
    const replaced = connectionsReplaced(.lifetime);
    connectionReplaced(.lifetime);
    try std.testing.expectEqual(replaced + 1, connectionsReplaced(.lifetime));
}
