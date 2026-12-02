const std = @import("std");
const proto = @import("_proto.zig");
const Reader = proto.Reader;

const CommandComplete = @This();

tag: []const u8,

pub fn parse(data: []const u8) !CommandComplete {
    var reader = Reader.init(data);
    return .{
        .tag = try reader.restAsString(),
    };
}

/// A CommandComplete tag that names a counting command but does not carry a
/// well-formed count. The statement ran, but how many rows it touched is not
/// known, and reporting 0 would be a claim the server never made.
pub const CountError = error{MalformedCommandTag};

/// The rows the completed command affected, as its tag reports them.
pub fn rowsAffected(self: CommandComplete) CountError!?i64 {
    return rowCount(self.tag);
}

/// Read a command tag (without its terminating NUL).
///
/// PostgreSQL gives a count to exactly these commands, in exactly these
/// shapes: `INSERT <oid> <rows>`, and `<CMD> <rows>` for DELETE, UPDATE,
/// MERGE, SELECT (also CREATE TABLE AS / SELECT INTO), MOVE, FETCH and COPY.
/// Every other tag (`CREATE TABLE`, `BEGIN`, `SET`, ...) carries no count and
/// answers null. A counting command whose tag is anything but its shape (no
/// count, a non-digit, a sign, a count past i64, trailing bytes) is refused:
/// the old reader took the trailing digit run and read "no digits" as "no
/// count", so `UPDATE x` reported 0 rows affected.
pub fn rowCount(tag: []const u8) CountError!?i64 {
    const space = std.mem.findScalar(u8, tag, ' ') orelse {
        return if (isCountingCommand(tag)) error.MalformedCommandTag else null;
    };
    const command = tag[0..space];
    const rest = tag[space + 1 ..];
    if (std.mem.eql(u8, command, "INSERT")) {
        const oid_end = std.mem.findScalar(u8, rest, ' ') orelse return error.MalformedCommandTag;
        _ = try decimal(rest[0..oid_end]);
        return try decimal(rest[oid_end + 1 ..]);
    }
    if (isCountingCommand(command)) return try decimal(rest);
    return null;
}

fn isCountingCommand(command: []const u8) bool {
    const counting = [_][]const u8{ "INSERT", "DELETE", "UPDATE", "MERGE", "SELECT", "MOVE", "FETCH", "COPY" };
    for (counting) |name| {
        if (std.mem.eql(u8, command, name)) return true;
    }
    return false;
}

/// An unsigned decimal that fits i64: one or more ASCII digits and nothing
/// else. `std.fmt.parseInt` would also take a sign and `_` separators, which
/// no server writes.
fn decimal(text: []const u8) CountError!i64 {
    if (text.len == 0) return error.MalformedCommandTag;
    var value: i64 = 0;
    for (text) |b| {
        if (b < '0' or b > '9') return error.MalformedCommandTag;
        const times_ten = @mulWithOverflow(value, 10);
        if (times_ten[1] != 0) return error.MalformedCommandTag;
        const plus = @addWithOverflow(times_ten[0], @as(i64, b - '0'));
        if (plus[1] != 0) return error.MalformedCommandTag;
        value = plus[0];
    }
    return value;
}

const t = proto.testing;
test "CommandComplete: parse" {
    var buf = try proto.Buffer.init(t.allocator, 128);
    defer buf.deinit();

    {
        // not a string (not null terminated)
        try buf.write("123");
        try t.expectError(error.NotAString, CommandComplete.parse(buf.string()));
    }

    {
        // V2: zero-length remainder (pos == data.len) must not read r[SIZE_MAX];
        // restAsString returns error.NotAString instead of an OOB read.
        try t.expectError(error.NotAString, CommandComplete.parse(""));
    }

    {
        // success
        buf.reset();
        try buf.write("CREATE ROLE");
        try buf.writeByte(0);

        const c = try CommandComplete.parse(buf.string());
        try t.expectString("CREATE ROLE", c.tag);
    }
}

test "CommandComplete: rowsAffected" {
    try t.expectEqual(null, try (CommandComplete{ .tag = "DROP ROLE" }).rowsAffected());
    try t.expectEqual(1, try (CommandComplete{ .tag = "INSERT 392 1" }).rowsAffected());
    try t.expectEqual(9392, try (CommandComplete{ .tag = "DELETE 9392" }).rowsAffected());
    try t.expectEqual(null, try (CommandComplete{ .tag = "" }).rowsAffected());
    try t.expectEqual(1, try (CommandComplete{ .tag = "SELECT 1" }).rowsAffected());
    try t.expectError(error.MalformedCommandTag, (CommandComplete{ .tag = "UPDATE x" }).rowsAffected());
}
