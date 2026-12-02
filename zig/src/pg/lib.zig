// Exposed within this library — incorporated into hyperdjango
const std = @import("std");

pub const log = std.log.scoped(.pg);

pub const types = @import("types.zig");
pub const proto = @import("proto.zig");
pub const auth = @import("auth.zig");
pub const conn = @import("conn.zig");
pub const Conn = conn.Conn;
pub const Stmt = @import("stmt.zig").Stmt;
pub const Pool = @import("pool.zig").Pool;
pub const pool = @import("pool.zig");
pub const stream = @import("stream.zig");
pub const Stream = stream.Stream;
pub const metrics = @import("metrics.zig");
pub const tls = @import("tls.zig");
pub const gss = @import("gss.zig");
pub const cancel = @import("cancel.zig");
pub const fileio = @import("fileio.zig");
pub const default_column_names = true;

const result = @import("result.zig");
pub const Row = result.Row;
pub const RowUnsafe = result.RowUnsafe;
pub const Result = result.Result;
pub const Iterator = result.Iterator;
pub const IteratorUnsafe = result.IteratorUnsafe;
pub const QueryRow = result.QueryRow;
pub const QueryRowUnsafe = result.QueryRowUnsafe;
pub const Mapper = result.Mapper;

const reader = @import("reader.zig");
pub const Reader = reader.Reader;
pub const Message = reader.Message;

pub const testing = @import("t.zig");

const root = @import("root");
const _assert = blk: {
    if (@hasDecl(root, "pg_assert")) {
        break :blk root.pg_assert;
    }
    break :blk @import("builtin").optimize.runtimeSafety();
};

pub fn assert(ok: bool) void {
    if (comptime _assert) {
        std.debug.assert(ok);
    }
}

pub fn verifyDecodeType(comptime fail_mode: FailMode, comptime T: type, comptime expected_oids: []const i32, actual: i32) !void {
    if (comptime fail_mode == .safe) {
        if (isExpectedId(expected_oids, actual)) {
            return;
        }
        return error.InvalidType;
    }

    if (comptime _assert == false) {
        return;
    }

    if (isExpectedId(expected_oids, actual)) {
        return;
    }

    log.warn("PostgreSQL value of type {s} cannot be read into a " ++ @typeName(T) ++ ". " ++
        "pg.zig has strict type checking when reading value.", .{types.oidToString(actual)});
    // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe, Conn.rowUnsafeOpts
    // and Result.nextUnsafe, and nothing in this extension calls them - every query path takes
    // .safe, where a value the server did not describe the way the caller asked for is returned
    // as a TypeError instead of aborting the process.
    unreachable;
}

fn isExpectedId(comptime expected_oids: []const i32, actual: i32) bool {
    inline for (expected_oids) |expected_oid| {
        if (expected_oid == actual) {
            return true;
        }
    }
    return false;
}

pub fn verifyNotNull(comptime fail_mode: FailMode, comptime T: type, is_null: bool) !void {
    if (comptime fail_mode == .safe) {
        if (is_null == false) {
            return;
        }
        return error.UnexpectedNull;
    }

    if (comptime _assert == false) {
        return;
    }

    if (is_null == false) {
        return;
    }

    log.warn("PostgreSQL null column cannot be read into non-optional type (" ++ @typeName(T) ++ "). " ++
        "pg.zig has strict type checking when reading value.", .{});
    // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe, Conn.rowUnsafeOpts
    // and Result.nextUnsafe, and nothing in this extension calls them - every query path takes
    // .safe, where a value the server did not describe the way the caller asked for is returned
    // as a TypeError instead of aborting the process.
    unreachable;
}

pub fn verifyColumnName(comptime fail_mode: FailMode, name: []const u8, valid: bool) !void {
    if (comptime fail_mode == .safe) {
        if (valid) {
            return;
        }
        return error.UnknownColumnName;
    }

    if (comptime _assert == false) {
        return;
    }

    if (valid) {
        return;
    }

    log.warn("Unknown column name '{s}'", .{name});
    // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe, Conn.rowUnsafeOpts
    // and Result.nextUnsafe, and nothing in this extension calls them - every query path takes
    // .safe, where a value the server did not describe the way the caller asked for is returned
    // as a TypeError instead of aborting the process.
    unreachable;
}

pub const Binary = struct {
    data: []const u8,
};

pub const FailMode = enum {
    safe,
    unsafe,
};

pub const TypeError = error{
    InvalidType,
    UnexpectedNull,
    UnknownColumnName,
    // A wire value whose inner length prefix / payload is inconsistent with the
    // bytes actually present (truncated, oversized, or negative-length field).
    // Raised by decoders that validate inner field lengths against the payload.
    InvalidData,
};
