const std = @import("std");
const lib = @import("lib.zig");
const buffer = @import("buffer");

// These are nested inside the the Types structure so that we can generate an
// oid => encoding maping. See the oidEncoding function.
pub const OID = struct {
    decimal: i32,
    // bounded: an OID is an i32, so its encoded form is exactly the four bytes
    // std.mem.writeInt(i32, ...) writes. No length from outside reaches it.
    encoded: [4]u8,

    pub fn make(decimal: i32) OID {
        // bounded: exactly the four bytes a big-endian i32 occupies.
        var encoded: [4]u8 = undefined;
        std.mem.writeInt(i32, &encoded, decimal, .big);
        return .{
            .decimal = decimal,
            .encoded = encoded,
        };
    }
};

// bounded: the PostgreSQL format code is a fixed two-byte field and these two
// constants are the only values it takes.
pub const text_encoding = [2]u8{ 0, 0 };
// bounded: the fixed two-byte binary format code.
pub const binary_encoding = [2]u8{ 0, 1 };

/// The ceiling on every length the PostgreSQL frontend protocol carries in an
/// i32: a Bind parameter's byte count, an array element's byte count, the
/// fill-in for a variable-length value whose size was not known when its
/// placeholder was written.
///
/// A parameter arrives here as a `[]const u8` that came from a Python object,
/// so its length is chosen by whatever the application passed — nothing in this
/// process caps it. `@intCast` on that length is a promise the caller cannot
/// keep: in ReleaseFast a 2 GiB value wraps to a negative i32 and PostgreSQL
/// reads the following bytes as the next field, which is protocol corruption
/// inside a valid-looking frame; in Debug it aborts the server. Refusing is the
/// only honest answer, and it reaches Python as a normal query failure.
pub const max_wire_len: usize = std.math.maxInt(i32);

/// `len` as the i32 the wire wants, or a refusal.
pub fn wireLen(len: usize) error{ValueTooLargeForWire}!i32 {
    if (len > max_wire_len) return error.ValueTooLargeForWire;
    // checked: `len` was compared against max_wire_len == maxInt(i32) directly above.
    return @intCast(len);
}

/// The same ceiling for a message-length field the driver writes as a u32.
/// The protocol's field is an int32, so `maxInt(i32)` is the bound whichever
/// signedness the local code happens to use.
pub fn wireLenU32(len: usize) error{ValueTooLargeForWire}!u32 {
    if (len > max_wire_len) return error.ValueTooLargeForWire;
    // checked: `len` was compared against max_wire_len == maxInt(i32) directly above.
    return @intCast(len);
}

/// The protocol counts a statement's parameters in a single int16 field, so
/// 65535 is not a limit this driver chose - it is the number the wire can say.
pub const max_wire_params: usize = std.math.maxInt(u16);

/// `count` as the u16 the wire wants, or a refusal.
///
/// The count comes from the caller's parameter list, which came from a Python
/// sequence, so nothing in this process caps it. `@intCast` of 65536 is 0 in
/// ReleaseFast: PostgreSQL would then read the parameter data as the start of
/// the next field, which is protocol corruption inside a well-formed frame.
pub fn wireParamCount(count: usize) error{TooManyParameters}!u16 {
    if (count > max_wire_params) return error.TooManyParameters;
    // checked: `count` was compared against maxInt(u16) directly above.
    return @intCast(count);
}

// Any "decodeKnown" you see is just an optimization to avoid extra assertions
// when decoding an individual array value. Once we know the array type, we don't
// need to assert the oid of each individual value.

// Every supported type is here. This includes the format we want to
// encode/decode (text or binary), and the logic for encoding and decoding.

pub const Cidr = @import("types/cidr.zig").Cidr;
pub const Numeric = @import("types/numeric.zig").Numeric;
pub const Vector = @import("types/vector.zig").Vector;
pub const tsearch = @import("types/tsearch.zig");
pub const catalog = @import("types/catalog.zig");
pub const render = @import("types/render.zig");
pub const ClientEncoding = @import("types/client_encoding.zig").ClientEncoding;

/// The OIDs of the extension types this driver decodes, as ONE database
/// assigned them: `CREATE EXTENSION` numbers a type when it is installed, so
/// two databases — two pools — can give pgvector's `vector` two different
/// OIDs, and the OID one database gave it can be an unrelated type in another.
/// A pool holds its database's (`Pool.extensionOids`), every result is stamped
/// with its pool's when it is created, and every row carries its result's. 0
/// means not registered: the type decodes through the fallback.
pub const ExtensionOids = struct {
    vector: i32 = 0,
    hstore: i32 = 0,
};
pub const Char = struct {
    // A blank-padded char
    pub const oid = OID.make(1042);
    const encoding = &binary_encoding;

    fn encode(value: u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Char.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 1 }); // length of our data
        return buf.writeByte(value);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) u8 else lib.TypeError!u8 {
        lib.verifyDecodeType(fail_mode, u8, &.{Char.oid.decimal}, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return data[0];
    }

    pub fn decodeKnown(data: []const u8) u8 {
        // Wire field may be shorter than the type width (truncated/desynced row).
        // Guard before the read so the row.get / iterator / record paths return a
        // sentinel instead of over-reading past the slice.
        if (data.len < 1) return 0;
        return data[0];
    }
};

pub const Int16 = struct {
    pub const oid = OID.make(21);
    const encoding = &binary_encoding;

    fn encode(value: i16, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Int16.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 2 }); // length of our data
        return buf.writeIntBig(i16, value);
    }

    fn encodeUnsigned(value: u16, buf: *buffer.Buffer, format_pos: usize) !void {
        if (value > 32767) return error.UnsignedIntWouldBeTruncated;
        // checked: the line above refuses any value above 32767, the largest i16.
        return Int16.encode(@intCast(value), buf, format_pos);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) i16 else lib.TypeError!i16 {
        lib.verifyDecodeType(fail_mode, i16, &.{Int16.oid.decimal}, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return Int16.decodeKnown(data);
    }

    pub fn decodeKnown(data: []const u8) i16 {
        if (data.len < 2) return 0;
        return std.mem.readInt(i16, data[0..2], .big);
    }
};

pub const Int32 = struct {
    pub const oid = OID.make(23);
    const encoding = &binary_encoding;

    fn encode(value: i32, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Int32.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 4 }); // length of our data
        return buf.writeIntBig(i32, value);
    }

    fn encodeUnsigned(value: u32, buf: *buffer.Buffer, format_pos: usize) !void {
        if (value > 2147483647) return error.UnsignedIntWouldBeTruncated;
        // checked: the line above refuses any value above 2147483647, the largest i32.
        return Int32.encode(@intCast(value), buf, format_pos);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) i32 else lib.TypeError!i32 {
        lib.verifyDecodeType(fail_mode, i32, &.{ Int32.oid.decimal, Xid.oid.decimal }, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return Int32.decodeKnown(data);
    }

    pub fn decodeKnown(data: []const u8) i32 {
        if (data.len < 4) return 0;
        return std.mem.readInt(i32, data[0..4], .big);
    }
};

pub const Int64 = struct {
    pub const oid = OID.make(20);
    const encoding = &binary_encoding;

    fn encode(value: i64, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Int64.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 8 }); // length of our data
        return buf.writeIntBig(i64, value);
    }

    fn encodeUnsigned(value: u64, buf: *buffer.Buffer, format_pos: usize) !void {
        if (value > 9223372036854775807) return error.UnsignedIntWouldBeTruncated;
        // checked: the line above refuses any value above the largest i64.
        return Int64.encode(@intCast(value), buf, format_pos);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) i64 else lib.TypeError!i64 {
        switch (data_oid) {
            Timestamp.oid.decimal, TimestampTz.oid.decimal => return Timestamp.decodeKnown(data),
            else => {
                lib.verifyDecodeType(fail_mode, i64, &.{ Int64.oid.decimal, PgLSN.oid.decimal, Xid8.oid.decimal }, data_oid) catch |err| {
                    // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
                    // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
                    // them - tests/test_native_bounds_gate.py fails the build if anything starts -
                    // so every query path takes .safe, where an OID the server did not promise is
                    // returned as a TypeError instead of aborting the process.
                    if (comptime fail_mode == .unsafe) unreachable;
                    return err;
                };
                return Int64.decodeKnown(data);
            },
        }
    }

    pub fn decodeKnown(data: []const u8) i64 {
        if (data.len < 8) return 0;
        return std.mem.readInt(i64, data[0..8], .big);
    }
};

pub const Timestamp = struct {
    pub const oid = OID.make(1114);
    const encoding = &binary_encoding;
    const us_from_epoch_to_y2k = 946_684_800_000_000;

    fn encode(value: i64, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Timestamp.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 8 }); // length of our data
        return buf.writeIntBig(i64, value - us_from_epoch_to_y2k);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) i64 else lib.TypeError!i64 {
        lib.verifyDecodeType(fail_mode, i64, &.{ Timestamp.oid.decimal, TimestampTz.oid.decimal }, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return Timestamp.decodeKnown(data);
    }

    pub fn decodeKnown(data: []const u8) i64 {
        // Guard the fixed 8-byte read; a truncated field yields the epoch base
        // (payload-zero) sentinel rather than over-reading.
        if (data.len < 8) return us_from_epoch_to_y2k;
        return std.mem.readInt(i64, data[0..8], .big) + us_from_epoch_to_y2k;
    }
};

pub const TimestampTz = struct {
    pub const oid = OID.make(1184);
    const encoding = &binary_encoding;
};

pub const Float32 = struct {
    pub const oid = OID.make(700);
    const encoding = &binary_encoding;

    fn encode(value: f32, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Float32.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 4 }); // length of our data
        const tmp: *i32 = @ptrCast(@constCast(&value));
        return buf.writeIntBig(i32, tmp.*);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) f32 else lib.TypeError!f32 {
        lib.verifyDecodeType(fail_mode, f32, &.{Float32.oid.decimal}, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return Float32.decodeKnown(data);
    }

    pub fn decodeKnown(data: []const u8) f32 {
        if (data.len < 4) return 0;
        const n = std.mem.readInt(i32, data[0..4], .big);
        const tmp: *f32 = @ptrCast(@constCast(&n));
        return tmp.*;
    }
};

pub const Float64 = struct {
    pub const oid = OID.make(701);
    const encoding = &binary_encoding;

    fn encode(value: f64, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Float64.encoding, format_pos);

        try buf.write(&.{ 0, 0, 0, 8 }); // length of our data
        // not sure if this is the best option...
        const tmp: *i64 = @ptrCast(@constCast(&value));
        return buf.writeIntBig(i64, tmp.*);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) f64 else lib.TypeError!f64 {
        switch (data_oid) {
            Numeric.oid.decimal => {
                const numeric = Numeric.decode(fail_mode, data, data_oid);
                if (comptime fail_mode == .unsafe) {
                    return numeric.toFloat();
                }
                return (try numeric).toFloat();
            },
            else => {
                lib.verifyDecodeType(fail_mode, f64, &.{Float64.oid.decimal}, data_oid) catch |err| {
                    // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
                    // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
                    // them - tests/test_native_bounds_gate.py fails the build if anything starts -
                    // so every query path takes .safe, where an OID the server did not promise is
                    // returned as a TypeError instead of aborting the process.
                    if (comptime fail_mode == .unsafe) unreachable;
                    return err;
                };
                return Float64.decodeKnown(data);
            },
        }
    }

    pub fn decodeKnown(data: []const u8) f64 {
        if (data.len < 8) return 0;
        const n = std.mem.readInt(i64, data[0..8], .big);
        const tmp: *f64 = @ptrCast(@constCast(&n));
        return tmp.*;
    }
};

pub const Bool = struct {
    pub const oid = OID.make(16);
    const encoding = &binary_encoding;

    fn encode(value: bool, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Bool.encoding, format_pos);
        try buf.write(&.{ 0, 0, 0, 1 }); // length of our data
        return buf.writeByte(if (value) 1 else 0);
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) bool else lib.TypeError!bool {
        lib.verifyDecodeType(fail_mode, bool, &.{Bool.oid.decimal}, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return decodeKnown(data);
    }

    pub fn decodeKnown(data: []const u8) bool {
        if (data.len < 1) return false;
        return data[0] == 1;
    }
};

pub const String = struct {
    pub const oid = OID.make(25);
    /// Text, in both directions, and the two directions want it for different
    /// reasons.
    ///
    /// As a PARAMETER format it is load-bearing. Every value this extension
    /// binds arrives from Python as bytes and is handed to `String.encode`
    /// whenever the parameter's type is not one the binder has a native
    /// encoder for, and the server then parses those bytes with the *inferred*
    /// parameter type's input function. `WHERE id = $1` with the Python string
    /// "42" works because the server runs `int4in` over `42`; saying binary
    /// would ask `int4recv` to read two ASCII bytes as a four-byte integer.
    ///
    /// As a RESULT format it is free: `textout` and `textsend` both hand back
    /// the string's own bytes, so a `text` column is byte-identical either way
    /// and the text path spares the server a StringInfo per value. It is the
    /// one entry in this table that is not binary, which is why the decoders
    /// that assume binary are careful to say they mean the OIDs nothing here
    /// names.
    const encoding = &text_encoding;

    fn encode(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(String.encoding, format_pos);
        var view = try buf.skip(4 + value.len);
        view.writeIntBig(i32, try wireLen(value.len));
        view.write(value);
    }
};

/// The value an empty Python sequence is bound as, recognised by ADDRESS.
///
/// An empty list has no element to take a type from, so the bytes alone
/// cannot say what the caller meant: `[]` is also an ordinary two-character
/// string, and `{}` is also the JSON form of an empty dict. Whichever
/// spelling the binder chose, some column type would receive the wrong one
/// and a `malformed array literal` or a JSON object where an array belongs
/// was the result.
///
/// So the empty sequence is not encoded at the source at all. The extraction
/// side stores THIS slice, and `bindSlice` recognises it by pointer identity
/// — not by its contents — at which point the parameter's OID is known,
/// because the server described the statement, and the empty sequence can be
/// spelled the way that OID's input function reads it. No value from Python
/// can alias it: every other parameter's bytes come from a Python buffer or
/// from a different static string in this extension.
///
/// The contents are the JSON spelling so that a path which somehow sends the
/// slice without consulting `bindSlice` behaves as this driver did before.
pub const empty_sequence_param: []const u8 = &empty_sequence_bytes;
// bounded: the two characters of the JSON empty-array literal, written out here in
// full. Nothing is ever copied into it - it is a constant this file compares an
// address against.
const empty_sequence_bytes = [_]u8{ '[', ']' };

/// True when `value` is the empty-sequence marker itself rather than a
/// caller's two bytes that happen to read the same.
pub fn isEmptySequenceParam(value: []const u8) bool {
    return value.len == empty_sequence_bytes.len and value.ptr == &empty_sequence_bytes;
}

pub const Bytea = struct {
    pub const oid = OID.make(17);
    const encoding = &binary_encoding;

    fn encode(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(Bytea.encoding, format_pos);
        var view = try buf.skip(4 + value.len);
        view.writeIntBig(i32, try wireLen(value.len));
        view.write(value);
    }

    pub fn decode(data: []const u8, data_oid: i32) []const u8 {
        switch (data_oid) {
            JSONB.oid.decimal => return JSONB.decodeKnown(data),
            else => return data,
        }
    }

    pub fn decodeKnown(data: []const u8) []const u8 {
        return data;
    }

    pub fn decodeKnownMutable(data: []const u8) []u8 {
        // we know the underlying []u8 is mutable, it comes from our Reader
        return @constCast(data);
    }
};

pub const UUID = struct {
    pub const oid = OID.make(2950);
    const encoding = &binary_encoding;

    fn encode(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(UUID.encoding, format_pos);
        var view = try buf.skip(20);
        view.write(&.{ 0, 0, 0, 16 });
        switch (value.len) {
            16 => view.write(value),
            36 => view.write(&(try UUID.toBytes(value))),
            else => return error.InvalidUUID,
        }
    }

    pub fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) []const u8 else lib.TypeError![]const u8 {
        lib.verifyDecodeType(fail_mode, []const u8, &.{UUID.oid.decimal}, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return data;
    }

    const hex = "0123456789abcdef";
    // bounded: the sixteen byte positions of a UUID inside its 36-character text
    // form - a compile-time table, not a length chosen by an input.
    const encoded_pos = [16]u8{ 0, 2, 4, 6, 9, 11, 14, 16, 19, 21, 24, 26, 28, 30, 32, 34 };
    // bounded: one entry per possible u8, indexed only by a byte read from the
    // input, so every index is in range by the type of the index.
    const hex_to_nibble = [256]u8{
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0x00, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07,
        0x08, 0x09, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x0f, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0x0a, 0x0b, 0x0c, 0x0d, 0x0e, 0x0f, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
        0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff, 0xff,
    };

    // bounded: the canonical text form of a UUID is exactly 36 characters; the
    // guard below refuses any input that is not the sixteen binary bytes.
    pub fn toString(uuid: []const u8) ![36]u8 {
        if (uuid.len != 16) {
            return error.InvalidUUID;
        }

        // bounded: 36 characters, written at fixed offsets from a 16-byte input that
        // the guard above has already confirmed is 16 bytes.
        var out: [36]u8 = undefined;
        out[8] = '-';
        out[13] = '-';
        out[18] = '-';
        out[23] = '-';

        inline for (encoded_pos, 0..) |i, j| {
            out[i + 0] = hex[uuid[j] >> 4];
            out[i + 1] = hex[uuid[j] & 0x0f];
        }
        return out;
    }

    // bounded: a UUID is exactly 16 bytes; the guard below refuses any string
    // that is not 36 characters with hyphens in the four canonical positions.
    pub fn toBytes(str: []const u8) ![16]u8 {
        if (str.len != 36 or str[8] != '-' or str[13] != '-' or str[18] != '-' or str[23] != '-') {
            return error.InvalidUUID;
        }

        // bounded: 16 bytes, filled from the sixteen fixed hex positions of a string
        // the guard above confirmed is 36 characters long.
        var out: [16]u8 = undefined;
        inline for (encoded_pos, 0..) |i, j| {
            const hi = hex_to_nibble[str[i + 0]];
            const lo = hex_to_nibble[str[i + 1]];
            if (hi == 0xff or lo == 0xff) {
                return error.InvalidUUID;
            }
            out[j] = hi << 4 | lo;
        }
        return out;
    }
};

pub const PgLSN = struct {
    pub const oid = OID.make(3220);
    const encoding = &binary_encoding;
};

pub const Xid = struct {
    pub const oid = OID.make(28);
    const encoding = &binary_encoding;
};

pub const Xid8 = struct {
    pub const oid = OID.make(5069);
    const encoding = &binary_encoding;
};

pub const MacAddr = struct {
    pub const oid = OID.make(829);
    const encoding = &binary_encoding;

    fn encode(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        if (value.len != 6) {
            // assume this is a text representation
            return String.encode(value, buf, format_pos);
        }
        buf.writeAt(MacAddr.encoding, format_pos);
        var view = try buf.skip(4 + value.len);
        view.writeIntBig(i32, try wireLen(value.len));
        view.write(value);
    }
};

pub const MacAddr8 = struct {
    pub const oid = OID.make(774);
    const encoding = &binary_encoding;

    fn encode(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        if (value.len != 8) {
            // assume this is a text representation
            return String.encode(value, buf, format_pos);
        }
        buf.writeAt(MacAddr8.encoding, format_pos);
        var view = try buf.skip(4 + value.len);
        view.writeIntBig(i32, try wireLen(value.len));
        view.write(value);
    }
};

// ── A Python sequence parameter, and why a bind was refused ─────────────────
//
// A Python list or tuple is two values at once until the server says what the
// parameter is: an array (`int8[]`, `text[]`, an enum array, any array type)
// or a JSON document (`json`, `jsonb`). The extraction side spells it as the
// PostgreSQL array literal `{a,b}` and registers it here; `bindSlice`, which
// has the OID the server described, asks for the JSON document only when the
// OID is json or jsonb, and sends the literal otherwise.
//
// The JSON document is written from the Python value itself by the bind-mode
// JSON writer — never rebuilt from the literal's text. The literal is untyped
// text: `1.0` and `-0.0` read back from it as the integers 1 and 0, a NaN
// element became the string "NaN", and a caller's plain STRING that happened
// to look like a literal (`'{1,2}'`) was silently turned into the JSON array
// `[1,2]` instead of reaching PostgreSQL as the text it was.

/// One sequence parameter of the statement being bound on this thread.
pub const SequenceParam = struct {
    /// The array literal the parameter was stored as, recognised by ADDRESS:
    /// the extraction side wrote it into its own buffer, where no caller's
    /// bytes can live.
    literal: []const u8,
    /// Owner of the Python value the JSON document is written from.
    context: *anyopaque,
    /// The sequence's JSON document, written on first request; a value JSON
    /// has no form for is `error.BindRefused` with the reason in `bind_failure`.
    json_document: *const fn (context: *anyopaque) error{BindRefused}![]const u8,
};

/// The sequence parameters of the statement this thread is binding. Set by
/// the extraction side once every parameter is encoded and emptied when its
/// buffers are released; bind reads it only for a json/jsonb parameter.
pub threadlocal var sequence_params: []const SequenceParam = &.{};

fn sequenceParamFor(value: []const u8) ?*const SequenceParam {
    for (sequence_params) |*s| {
        if (s.literal.ptr == value.ptr and s.literal.len == value.len) return s;
    }
    return null;
}

/// Why the last bind on this thread was refused, kept until the error is
/// reported. A Zig error name alone ("InvalidUUID", "BindRefused") says
/// neither which parameter nor what to change; this carries both to the
/// message the caller reads.
pub const BindFailure = struct {
    // bounded: 256 bytes of explanation; `refuseBind` cuts longer text at a
    // UTF-8 character boundary.
    text: [256]u8 = undefined,
    text_len: usize = 0,
    /// 0-based index of the parameter whose bind failed, when a bind did.
    param_index: ?usize = null,
    /// The Zig error the statement failed with, when nothing more is known.
    err_name: []const u8 = "",
    dirty: bool = false,

    pub fn explanation(self: *const BindFailure) []const u8 {
        return self.text[0..self.text_len];
    }
};

pub threadlocal var bind_failure: BindFailure = .{};

/// Forget the previous statement's failure. Called where a statement starts,
/// so a failure nobody reported can never be attached to a later one.
pub fn clearBindFailure() void {
    if (!bind_failure.dirty) return;
    bind_failure = .{};
}

/// Refuse a bind with a sentence saying why.
pub fn refuseBind(comptime fmt: []const u8, args: anytype) error{BindRefused} {
    var w = std.Io.Writer.fixed(&bind_failure.text);
    w.print(fmt, args) catch {};
    bind_failure.text_len = utf8Prefix(bind_failure.text[0..w.end]);
    bind_failure.dirty = true;
    return error.BindRefused;
}

/// Record which parameter a failed bind was, and the error it failed with.
pub fn noteBindParam(index: usize, err: anyerror) void {
    if (bind_failure.param_index != null) return;
    bind_failure.param_index = index;
    bind_failure.err_name = @errorName(err);
    bind_failure.dirty = true;
}

/// Record the error a statement failed with, unless a bind already said more.
pub fn noteFailure(err: anyerror) void {
    if (bind_failure.err_name.len > 0) return;
    bind_failure.err_name = @errorName(err);
    bind_failure.dirty = true;
}

/// The longest prefix of `text` that ends on a UTF-8 character boundary, so a
/// cut explanation is still text a Python str can hold.
fn utf8Prefix(text: []const u8) usize {
    var end = text.len;
    var back: usize = 0;
    while (end > 0 and back < 4) : (back += 1) {
        const b = text[end - 1];
        if (b & 0x80 == 0) return end; // ASCII: complete
        if (b & 0xC0 == 0xC0) {
            // A lead byte: complete only if its whole sequence is present.
            const need: usize = if (b & 0xE0 == 0xC0) 2 else if (b & 0xF0 == 0xE0) 3 else 4;
            return if (back + 1 == need) end + back else end - 1;
        }
        end -= 1; // a continuation byte: walk back to its lead
    }
    return end;
}

/// True when a time's text names a UTC offset or a zone: `+05:30`, `-08`
/// after the clock, a trailing `Z`, or a zone name such as `Europe/Paris`.
fn timeTextHasZone(text: []const u8) bool {
    var seen_colon = false;
    for (text) |ch| switch (ch) {
        ':' => seen_colon = true,
        '+', '/' => return true,
        '-' => if (seen_colon) return true,
        else => {},
    };
    return text.len > 0 and (text[text.len - 1] == 'Z' or text[text.len - 1] == 'z');
}

/// Whether `text` is a plain clock time — digits, ':' and '.' only, with at
/// least one ':'. PostgreSQL's time input also takes a full timestamp
/// ('2003-04-12 04:05:06'), a zone name ('04:05 PST') and words ('allballs'),
/// and keeps only the clock part of each: the date or the zone is dropped with
/// no error.
fn timeTextIsClock(text: []const u8) bool {
    var colon = false;
    for (text) |ch| switch (ch) {
        '0'...'9', '.' => {},
        ':' => colon = true,
        else => return false,
    };
    return colon;
}

test "timeTextIsClock: a clock time, and nothing that carries more" {
    try std.testing.expect(timeTextIsClock("12:00:00"));
    try std.testing.expect(timeTextIsClock("23:59:59.999999"));
    try std.testing.expect(!timeTextIsClock("2003-04-12 04:05:06"));
    try std.testing.expect(!timeTextIsClock("04:05 PST"));
    try std.testing.expect(!timeTextIsClock("allballs"));
    try std.testing.expect(!timeTextIsClock("1200"));
}

const time_oid: i32 = 1083;

pub const JSON = struct {
    pub const oid = OID.make(114);
    const encoding = &binary_encoding;

    fn encodeBytes(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(JSON.encoding, format_pos);
        var view = try buf.skip(4 + value.len);
        view.writeIntBig(i32, try wireLen(value.len));
        view.write(value);
    }

    fn encode(value: anytype, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(JSON.encoding, format_pos);
        const state = try Encode.variableLengthStart(buf);
        try std.json.Stringify.value(value, .{}, &buf.interface);
        try Encode.variableLengthFill(buf, state);
    }
};

pub const JSONB = struct {
    pub const oid = OID.make(3802);
    const encoding = &binary_encoding;

    fn encodeBytes(value: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(JSONB.encoding, format_pos);
        var view = try buf.skip(5 + value.len);
        // + 1 for the version
        view.writeIntBig(i32, try wireLen(value.len + 1));
        view.writeByte(1); // jsonb version
        view.write(value);
    }

    fn encode(value: anytype, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(JSON.encoding, format_pos);
        const state = try Encode.variableLengthStart(buf);
        try buf.writeByte(1); // jsonb version
        try std.json.Stringify.value(value, .{}, &buf.interface);
        try Encode.variableLengthFill(buf, state);
    }

    fn decode(comptime fail_mode: lib.FailMode, data: []const u8, data_oid: i32) if (fail_mode == .unsafe) []const u8 else lib.TypeError![]const u8 {
        lib.verifyDecodeType(fail_mode, []const u8, &.{JSONB.oid.decimal}, data_oid) catch |err| {
            // unreachable: the .unsafe fail mode is selected only by Conn.rowUnsafe,
            // Conn.rowUnsafeOpts and Result.nextUnsafe. Nothing in this extension calls
            // them - tests/test_native_bounds_gate.py fails the build if anything starts -
            // so every query path takes .safe, where an OID the server did not promise is
            // returned as a TypeError instead of aborting the process.
            if (comptime fail_mode == .unsafe) unreachable;
            return err;
        };
        return JSONB.decodeKnown(data);
    }

    /// The document after jsonb's one-byte version prefix. A payload shorter
    /// than the prefix (only a malformed or hostile peer sends one) yields empty
    /// text, which every JSON consumer refuses, never a slice past the end.
    pub fn decodeKnown(data: []const u8) []const u8 {
        // bounded: the slice starts at 1 only when data holds at least one byte.
        return if (data.len == 0) data else data[1..];
    }

    pub fn decodeKnownMutable(data: []const u8) []u8 {
        // we know the underlying []u8 is mutable, it comes from our Reader
        // bounded: the slice starts at 1 only when data holds at least one byte.
        return @constCast(if (data.len == 0) data else data[1..]);
    }
};

pub const Int16Array = struct {
    pub const oid = OID.make(1005);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Int16.oid.encoded, oid_pos);
        return Encode.writeIntArray(i16, values, buf);
    }

    fn encodeUnsigned(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        for (values) |v| {
            if (v > 32767) return error.UnsignedIntWouldBeTruncated;
        }
        buf.writeAt(&Int16.oid.encoded, oid_pos);
        return Encode.writeIntArray(i16, values, buf);
    }
};

pub const Int32Array = struct {
    pub const oid = OID.make(1007);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Int32.oid.encoded, oid_pos);
        return Encode.writeIntArray(i32, values, buf);
    }

    fn encodeUnsigned(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        for (values) |v| {
            if (v > 2147483647) return error.UnsignedIntWouldBeTruncated;
        }
        buf.writeAt(&Int32.oid.encoded, oid_pos);
        return Encode.writeIntArray(i32, values, buf);
    }
};

pub const Int64Array = struct {
    pub const oid = OID.make(1016);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Int64.oid.encoded, oid_pos);
        return Encode.writeIntArray(i64, values, buf);
    }

    fn encodeUnsigned(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        for (values) |v| {
            if (v > 9223372036854775807) return error.UnsignedIntWouldBeTruncated;
        }
        buf.writeAt(&Int64.oid.encoded, oid_pos);
        return Encode.writeIntArray(i64, values, buf);
    }
};

pub const TimestampArray = struct {
    pub const oid = OID.make(1115);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Timestamp.oid.encoded, oid_pos);
        try writeTimestampArray(values, buf);
    }
};

pub const TimestampTzArray = struct {
    pub const oid = OID.make(1185);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&TimestampTz.oid.encoded, oid_pos);
        try writeTimestampArray(values, buf);
    }
};

fn writeTimestampArray(values: anytype, buf: *buffer.Buffer) !void {
    const us_from_epoch_to_y2k = 946_684_800_000_000;

    // at most, every value is 12 bytes, 4 byte length + 8 byte value
    var view = try buf.skip(12 * values.len);

    const nullables = @typeInfo(@TypeOf(values)).pointer.child == ?i64;
    var null_count: usize = 0;

    for (values) |value| {
        var v: i64 = undefined;
        if (comptime nullables) {
            v = value orelse {
                null_count += 1;
                view.write(&.{ 255, 255, 255, 255 }); // null,
                continue;
            };
        } else v = value;
        view.write(&.{ 0, 0, 0, 8 }); // length of value
        view.writeIntBig(i64, v - us_from_epoch_to_y2k);
    }

    if (comptime nullables) {
        buf.truncate(null_count * 8);
    }
}

pub const Float32Array = struct {
    pub const oid = OID.make(1021);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Float32.oid.encoded, oid_pos);
        return writeFloatArray(f32, i32, values, buf);
    }
};

pub const Float64Array = struct {
    pub const oid = OID.make(1022);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Float64.oid.encoded, oid_pos);
        return writeFloatArray(f64, i64, values, buf);
    }
};

fn writeFloatArray(comptime F: type, comptime I: type, values: anytype, buf: *buffer.Buffer) !void {
    // The most space this can take, + 4 for the length;
    var view = try buf.skip((@sizeOf(I) + 4) * values.len);

    const nullables = @typeInfo(@typeInfo(@TypeOf(values)).pointer.child) == .optional;
    var null_count: usize = 0;

    for (values) |value| {
        var v: F = undefined;
        if (comptime nullables) {
            v = value orelse {
                null_count += 1;
                view.write(&.{ 255, 255, 255, 255 }); // null,
                continue;
            };
        } else v = value;

        const tmp: *I = @ptrCast(@constCast(&v));
        view.write(&.{ 0, 0, 0, @sizeOf(I) }); //length
        view.writeIntBig(I, tmp.*);
    }

    if (comptime nullables) {
        buf.truncate(null_count * @sizeOf(I));
    }
}

pub const BoolArray = struct {
    pub const oid = OID.make(1000);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Bool.oid.encoded, oid_pos);
        // at most every value takes 5 bytes, 4 for the length, 1 for the value
        var view = try buf.skip(5 * values.len);

        const nullables = @typeInfo(@typeInfo(@TypeOf(values)).pointer.child) == .optional;
        var null_count: usize = 0;

        for (values) |value| {
            var v: bool = undefined;
            if (comptime nullables) {
                v = value orelse {
                    null_count += 1;
                    view.write(&.{ 255, 255, 255, 255 }); // null,
                    continue;
                };
            } else v = value;

            // each value is prefixed with a 4 byte length
            if (v) {
                view.write(&.{ 0, 0, 0, 1, 1 });
            } else {
                view.write(&.{ 0, 0, 0, 1, 0 });
            }
        }

        if (comptime nullables) {
            buf.truncate(null_count);
        }
    }
};

pub const NumericArray = struct {
    pub const oid = OID.make(1231);
    const encoding = &binary_encoding;
    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Numeric.oid.encoded, oid_pos);

        for (values) |value| {
            try Numeric.encodeBuf(value, buf);
        }
    }
};

pub const CidrArray = struct {
    pub const oid = OID.make(651);
    pub const inet_oid = OID.make(1041);
    const encoding = &binary_encoding;
};

pub const MacAddrArray = struct {
    pub const oid = OID.make(1040);
    const encoding = &binary_encoding;

    fn encode(values: []const []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        // This has challenges. Do we have a binary representation or a text representation?
        // Or maybe we have a mix (maybe we shouldn't support that)?
        // We handle this with UUID by converting the text representation to binary
        // but it's harder wit MacAddr because it supports 7 different text representations
        // and I don't really want this library to become a text parsing library which attempts
        // to mimic what PostgreSQL does.
        // So we're going to send a text-encoded array with text values, which emans
        // we need to convert any binary representation to text (which is a lot easier).

        // The worst-case scenario is that each value takes 17 bytes. This is the
        // most verbose text-encoded value. When we encode a binary value as text
        // we'll use the most compact (12 bytes), but we might be given a 17-byte
        // text-encoded value, which we'll write as-is
        var l: usize = 0;
        for (values) |v| {
            // binary values will be encoded in a 12-byte text representation
            l += if (v.len == 6) 12 else v.len;
        }

        return Encode.writeTextEncodedArray(values, l, buf, format_pos, MacAddrArray.writeOneAsText);
    }

    fn writeOneAsText(value: []const u8, buf: *buffer.Buffer) void {
        if (value.len == 6) {
            // bounded: MacAddrArray.encode counted twelve bytes for every six-byte binary
            // value and Encode.writeTextEncodedArray reserved that total with
            // ensureUnusedCapacity before the first write, so this print of exactly twelve
            // hex characters goes into space the buffer already owns.
            buf.interface.print("{x:0>2}{x:0>2}{x:0>2}{x:0>2}{x:0>2}{x:0>2}", .{ value[0], value[1], value[2], value[3], value[4], value[5] }) catch unreachable;
        } else {
            buf.writeAssumeCapacity(value);
        }
    }
};

pub const MacAddr8Array = struct {
    pub const oid = OID.make(775);
    const encoding = &binary_encoding;

    fn encode(values: []const []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        // See comments in MacAddrArray.encode
        var l: usize = 0;
        for (values) |v| {
            // binary values will be encoded in a 16-byte text representation
            l += if (v.len == 8) 16 else v.len;
        }

        return Encode.writeTextEncodedArray(values, l, buf, format_pos, MacAddr8Array.writeOneAsText);
    }

    fn writeOneAsText(value: []const u8, buf: *buffer.Buffer) void {
        if (value.len == 8) {
            // bounded: MacAddr8Array.encode counted sixteen bytes for every eight-byte
            // binary value and Encode.writeTextEncodedArray reserved that total with
            // ensureUnusedCapacity before the first write, so this print of exactly sixteen
            // hex characters goes into space the buffer already owns.
            buf.interface.print("{x:0>2}{x:0>2}{x:0>2}{x:0>2}{x:0>2}{x:0>2}{x:0>2}{x:0>2}", .{ value[0], value[1], value[2], value[3], value[4], value[5], value[6], value[7] }) catch unreachable;
        } else {
            buf.writeAssumeCapacity(value);
        }
    }
};

pub const ByteaArray = struct {
    pub const oid = OID.make(1001);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Bytea.oid.encoded, oid_pos);
        return Encode.writeByteArray(values, buf);
    }
};

pub const StringArray = struct {
    pub const oid = OID.make(1009);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&String.oid.encoded, oid_pos);
        return Encode.writeByteArray(values, buf);
    }

    fn encodeEnum(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&String.oid.encoded, oid_pos);
        for (values.*) |value| {
            const str = @tagName(value);
            // bounded: @tagName is a comptime string literal from this program's own enum declaration,
            // so its length is a compile-time constant far inside an i32.
            try buf.writeIntBig(i32, @intCast(str.len));
            try buf.write(str);
        }
    }
};

pub const UUIDArray = struct {
    pub const oid = OID.make(2951);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&UUID.oid.encoded, oid_pos);

        const T = @typeInfo(@TypeOf(values)).pointer.child;
        const TT = switch (@typeInfo(T)) {
            .optional => |opt| opt.child,
            else => T,
        };
        const nullables = @typeInfo(T) == .optional;

        var null_count: usize = 0;

        // at most every value is 20 bytes, 4 byte length + 16 byte value
        var view = try buf.skip(20 * values.len);
        for (values) |value| {
            var v: TT = undefined;
            if (comptime nullables) {
                v = value orelse {
                    null_count += 1;
                    view.write(&.{ 255, 255, 255, 255 });
                    continue;
                };
            } else v = value;

            // An element is the uuid's TEXT, as a scalar uuid parameter is
            // (bindSlice). Sixteen bytes used to be taken as the raw value, so a
            // sixteen-character string such as `abcdefghijklmnop` was bound as
            // 61626364-6566-6768-696a-6b6c6d6e6f70. Only the canonical
            // 36-character form has a binary encoding to give here; every other
            // element is refused by name, because a binary array element cannot
            // be handed to PostgreSQL's text input the way a scalar can.
            view.write(&.{ 0, 0, 0, 16 }); // length of value
            view.write(&(try UUID.toBytes(v)));
        }

        if (comptime nullables) {
            buf.truncate(null_count * 16);
        }
    }
};

pub const JSONArray = struct {
    pub const oid = OID.make(199);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&JSON.oid.encoded, oid_pos);
        return Encode.writeByteArray(values, buf);
    }
};

pub const JSONBArray = struct {
    pub const oid = OID.make(3807);
    const encoding = &binary_encoding;

    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&JSONB.oid.encoded, oid_pos);
        if (@typeInfo(@typeInfo(@TypeOf(values)).pointer.child) == .optional) {
            return encodeNullables(values, buf);
        }

        // every value has a 5 byte prefix, a 4 byte length and a 1 byte version
        var len = values.len * 5;
        for (values) |value| {
            len += value.len;
        }

        var view = try buf.skip(len);
        for (values) |value| {
            // + 1 for the version
            view.writeIntBig(i32, try wireLen(value.len + 1));
            view.writeByte(1); // version
            view.write(value);
        }
    }

    fn encodeNullables(values: []const ?[]const u8, buf: *buffer.Buffer) !void {
        // every value has a 5 byte prefix, a 4 byte length and a 1 byte version
        var len = values.len * 5;
        for (values) |value| {
            if (value) |v| {
                len += v.len;
            }
        }

        var view = try buf.skip(len);
        for (values) |value| {
            if (value) |v| {
                // + 1 for the version
                view.writeIntBig(i32, try wireLen(v.len + 1));
                view.writeByte(1); // version
                view.write(v);
            } else {
                view.write(&.{ 255, 255, 255, 255 }); // null,
            }
        }
    }
};

pub const CharArray = struct {
    pub const oid = OID.make(1014);
    const encoding = &binary_encoding;

    // This is for a char[] bound to a []u8
    fn encodeOne(values: []const u8, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Char.oid.encoded, oid_pos);

        // every value has a 5 byte prefix, a 4 byte length and a 1 byte char
        const len = values.len * 5;
        var view = try buf.skip(len);
        for (values) |value| {
            view.write(&.{ 0, 0, 0, 1 });
            view.writeByte(value);
        }
    }

    // This is for a char[] bound to a [][]u8
    fn encode(values: anytype, buf: *buffer.Buffer, oid_pos: usize) !void {
        buf.writeAt(&Char.oid.encoded, oid_pos);
        return Encode.writeByteArray(values, buf);
    }
};

/// The result format code this driver asks PostgreSQL to send a column in.
///
/// Every type in this file states the format it wants as its `encoding`
/// declaration, and this loop is how that statement reaches the Bind message.
/// It selects with `@hasDecl` because an `oid` here is a `pub const` on the
/// type, not a struct FIELD; asking `@hasField` about it answered false for
/// every type in the file, so the loop matched nothing and every column of
/// every result was requested in binary no matter what its type declared.
///
/// An OID no type here names — a user enum, its array, pgvector, and every
/// built-in this table has no entry for — is requested in BINARY, which is
/// what the row decoders in db.zig and the JSON writer in result.zig are
/// written against.
fn resultEncodingFor(oid: i32) *const [2]u8 {
    inline for (@typeInfo(@This()).@"struct".decl_names) |decl_name| {
        const S = @field(@This(), decl_name);
        if (@typeInfo(@TypeOf(S)) == .type and @hasDecl(S, "oid")) {
            if (oid == S.oid.decimal) {
                return S.encoding;
            }
        }
    }
    return &binary_encoding;
}

pub const Encode = struct {
    // helpers for encoding data (or part of the data)
    pub fn writeIntArray(comptime T: type, values: anytype, buf: *buffer.Buffer) !void {
        const size = @sizeOf(T);
        // at most, every value is a 4 byte length + the size of the underlying it
        var view = try buf.skip((size + 4) * values.len);

        const nullables = @typeInfo(@typeInfo(@TypeOf(values)).pointer.child) == .optional;
        var null_count: usize = 0;

        // bounded: the four bytes of a big-endian i32 length prefix, a fixed protocol
        // field rather than a length that came from outside.
        var value_len: [4]u8 = undefined;
        // bounded: size is @sizeOf(T) for the comptime integer type being encoded, so
        // it is 2, 4 or 8 and known at compile time.
        std.mem.writeInt(i32, &value_len, @intCast(size), .big);

        for (values) |value| {
            var v: T = undefined;
            if (comptime nullables) {
                v = value orelse {
                    null_count += 1;
                    view.write(&.{ 255, 255, 255, 255 }); // null,
                    continue;
                };
            } else v = value;
            view.write(&value_len);
            view.writeIntBig(T, v);
        }

        if (comptime nullables) {
            buf.truncate(null_count * size);
        }
    }

    pub fn writeByteArray(values: anytype, buf: *buffer.Buffer) !void {
        if (@typeInfo(@typeInfo(@TypeOf(values)).pointer.child) == .optional) {
            return writeNullableByteArray(values, buf);
        }
        // each value has a 4 byte length prefix
        var len = values.len * 4;
        for (values) |value| {
            len += value.len;
        }

        var view = try buf.skip(len);
        for (values) |value| {
            view.writeIntBig(i32, try wireLen(value.len));
            view.write(value);
        }
    }

    pub fn writeNullableByteArray(values: []const ?[]const u8, buf: *buffer.Buffer) !void {
        // each value has a 4 byte length prefix
        var len = values.len * 4;
        for (values) |value| {
            if (value) |v| {
                len += v.len;
            }
        }

        var view = try buf.skip(len);
        for (values) |value| {
            if (value) |v| {
                view.writeIntBig(i32, try wireLen(v.len));
                view.write(v);
            } else {
                view.write(&.{ 255, 255, 255, 255 });
            }
        }
    }

    pub fn variableLengthStart(buf: *buffer.Buffer) !usize {
        try buf.write(&.{ 0, 0, 0, 0 }); // length placeholder
        return buf.len();
    }

    pub fn variableLengthFill(buf: *buffer.Buffer, pos: usize) !void {
        const len = buf.len() - pos;
        // bounded: the four bytes of a big-endian i32 length prefix.
        var encoded_len: [4]u8 = undefined;
        std.mem.writeInt(i32, &encoded_len, try wireLen(len), .big);
        buf.writeAt(&encoded_len, pos - 4);
    }

    pub fn writeTextEncodedArray(values: []const []const u8, values_len: usize, buf: *buffer.Buffer, format_pos: usize, writeFn: *const fn ([]const u8, *buffer.Buffer) void) !void {
        buf.writeAt(&text_encoding, format_pos);
        if (values.len == 0) {
            // empty array, with length prefix
            return buf.write(&.{ 0, 0, 0, 2, '{', '}' });
        }

        // We're relying one our caller to give us an accurate values_len
        // The total value length will be:
        //  2             + values_len    + values.len
        //  {} delimiter  + given to us   + ',' delimiter between values
        const max_len = 2 + values_len + values.len;
        try buf.ensureUnusedCapacity(max_len);

        // our max_len is just an estimate, we'll get the actual length and fill
        // it in later, for now, we skip the length
        var view = try buf.skip(4);
        const start = buf.len();
        buf.writeByteAssumeCapacity('{');
        for (values) |value| {
            writeFn(value, buf);
            buf.writeByteAssumeCapacity(',');
        }

        // strip out last comma
        buf.truncate(1);
        buf.writeByteAssumeCapacity('}');
        // -6 since the oid and the
        view.writeIntBig(i32, try wireLen(buf.len() - start));
    }

    // Fairly special case for text-encoded arrays where we _always_ want to quote the value
    // but don't need to escape. This idea is taken from Java's PostgreSQL JDBC driver
    // specificallly for dealing with possible scientific notation in float/numeric text values
    pub fn writeTextEncodedEscapedArray(values: []const []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        var l: usize = 0;
        for (values) |v| {
            // +2 for the quotes around the value we'll need
            l += v.len + 2;
        }
        return Encode.writeTextEncodedArray(values, l, buf, format_pos, writeQuotedValue);
    }

    fn writeQuotedValue(value: []const u8, buf: *buffer.Buffer) void {
        buf.writeByteAssumeCapacity('"');
        buf.writeAssumeCapacity(value);
        buf.writeByteAssumeCapacity('"');
    }

    // Fairly special case for text-encoded arrays where we _always_ want to quote the value
    // but don't need to escape. This idea is taken from Java's PostgreSQL JDBC driver
    // specificallly for dealing with possible scientific notation in float/numeric text values
    pub fn writeTextEncodedRawArray(values: []const []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        var l: usize = 0;
        for (values) |v| {
            l += v.len;
        }
        return Encode.writeTextEncodedArray(values, l, buf, format_pos, writeRawValue);
    }

    fn writeRawValue(value: []const u8, buf: *buffer.Buffer) void {
        buf.writeAssumeCapacity(value);
    }

    pub fn writeTextEncodedCharArray(values: []const u8, buf: *buffer.Buffer, format_pos: usize) !void {
        buf.writeAt(&text_encoding, format_pos);
        if (values.len == 0) {
            // empty array, with length prefix
            return buf.write(&.{ 0, 0, 0, 2, '{', '}' });
        }

        // 6 = 4-byte length + opening brace + closing brace
        // v.len * 5 is the max guess about how much room we'll need. 1 byte
        // per character, delimiter + double quotes + escape
        const estimated_len: usize = 6 + values.len * 5;
        try buf.ensureUnusedCapacity(estimated_len);

        // skip the length, which we'll fill later
        var view = try buf.skip(4);
        const start = buf.len();

        // https://www.postgresql.org/docs/current/arrays.html#ARRAYS-IO
        buf.writeByteAssumeCapacity('{');
        for (values) |c| {
            if (c == '"' or c == '\\') {
                buf.writeAssumeCapacity("\"\\");
                buf.writeByteAssumeCapacity(c);
                buf.writeByteAssumeCapacity('"');
            } else if (std.ascii.isWhitespace(c) or c == ',' or c == '{' or c == '}' or c == '\\') {
                buf.writeByteAssumeCapacity('"');
                buf.writeByteAssumeCapacity(c);
                buf.writeByteAssumeCapacity('"');
            } else {
                buf.writeByteAssumeCapacity(c);
            }
            buf.writeByteAssumeCapacity(',');
        }

        // strip out last comma
        buf.truncate(1);
        buf.writeByteAssumeCapacity('}');
        view.writeIntBig(i32, try wireLen(buf.len() - start));
    }
};

pub fn oidToString(oid: i32) []const u8 {
    switch (oid) {
        16 => return "T_bool",
        17 => return "T_bytea",
        18 => return "T_char",
        19 => return "T_name",
        20 => return "T_int8",
        21 => return "T_int2",
        22 => return "T_int2vector",
        23 => return "T_int4",
        24 => return "T_regproc",
        25 => return "T_text",
        26 => return "T_oid",
        27 => return "T_tid",
        28 => return "T_xid",
        29 => return "T_cid",
        30 => return "T_oidvector",
        32 => return "T_pg_ddl_command",
        71 => return "T_pg_type",
        75 => return "T_pg_attribute",
        81 => return "T_pg_proc",
        83 => return "T_pg_class",
        114 => return "T_json",
        142 => return "T_xml",
        143 => return "T__xml",
        194 => return "T_pg_node_tree",
        199 => return "T__json",
        210 => return "T_smgr",
        325 => return "T_index_am_handler",
        600 => return "T_point",
        601 => return "T_lseg",
        602 => return "T_path",
        603 => return "T_box",
        604 => return "T_polygon",
        628 => return "T_line",
        629 => return "T__line",
        650 => return "T_cidr",
        651 => return "T__cidr",
        700 => return "T_float4",
        701 => return "T_float8",
        702 => return "T_abstime",
        703 => return "T_reltime",
        704 => return "T_tinterval",
        705 => return "T_unknown",
        718 => return "T_circle",
        719 => return "T__circle",
        790 => return "T_money",
        791 => return "T__money",
        829 => return "T_macaddr",
        869 => return "T_inet",
        1000 => return "T__bool",
        1001 => return "T__bytea",
        1002 => return "T__char",
        1003 => return "T__name",
        1005 => return "T__int2",
        1006 => return "T__int2vector",
        1007 => return "T__int4",
        1008 => return "T__regproc",
        1009 => return "T__text",
        1010 => return "T__tid",
        1011 => return "T__xid",
        1012 => return "T__cid",
        1013 => return "T__oidvector",
        1014 => return "T__bpchar",
        1015 => return "T__varchar",
        1016 => return "T__int8",
        1017 => return "T__point",
        1018 => return "T__lseg",
        1019 => return "T__path",
        1020 => return "T__box",
        1021 => return "T__float4",
        1022 => return "T__float8",
        1023 => return "T__abstime",
        1024 => return "T__reltime",
        1025 => return "T__tinterval",
        1027 => return "T__polygon",
        1028 => return "T__oid",
        1033 => return "T_aclitem",
        1034 => return "T__aclitem",
        1040 => return "T__macaddr",
        1041 => return "T__inet",
        1042 => return "T_bpchar",
        1043 => return "T_varchar",
        1082 => return "T_date",
        1083 => return "T_time",
        1114 => return "T_timestamp",
        1115 => return "T__timestamp",
        1182 => return "T__date",
        1183 => return "T__time",
        1184 => return "T_timestamptz",
        1185 => return "T__timestamptz",
        1186 => return "T_interval",
        1187 => return "T__interval",
        1231 => return "T__numeric",
        1248 => return "T_pg_database",
        1263 => return "T__cstring",
        1266 => return "T_timetz",
        1270 => return "T__timetz",
        1560 => return "T_bit",
        1561 => return "T__bit",
        1562 => return "T_varbit",
        1563 => return "T__varbit",
        1700 => return "T_numeric",
        1790 => return "T_refcursor",
        2201 => return "T__refcursor",
        2202 => return "T_regprocedure",
        2203 => return "T_regoper",
        2204 => return "T_regoperator",
        2205 => return "T_regclass",
        2206 => return "T_regtype",
        2207 => return "T__regprocedure",
        2208 => return "T__regoper",
        2209 => return "T__regoperator",
        2210 => return "T__regclass",
        2211 => return "T__regtype",
        2249 => return "T_record",
        2275 => return "T_cstring",
        2276 => return "T_any",
        2277 => return "T_anyarray",
        2278 => return "T_void",
        2279 => return "T_trigger",
        2280 => return "T_language_handler",
        2281 => return "T_internal",
        2282 => return "T_opaque",
        2283 => return "T_anyelement",
        2287 => return "T__record",
        2776 => return "T_anynonarray",
        2842 => return "T_pg_authid",
        2843 => return "T_pg_auth_members",
        2949 => return "T__txid_snapshot",
        2950 => return "T_uuid",
        2951 => return "T__uuid",
        2970 => return "T_txid_snapshot",
        3115 => return "T_fdw_handler",
        3220 => return "T_pg_lsn",
        3221 => return "T__pg_lsn",
        3310 => return "T_tsm_handler",
        3500 => return "T_anyenum",
        3614 => return "T_tsvector",
        3615 => return "T_tsquery",
        3642 => return "T_gtsvector",
        3643 => return "T__tsvector",
        3644 => return "T__gtsvector",
        3645 => return "T__tsquery",
        3734 => return "T_regconfig",
        3735 => return "T__regconfig",
        3769 => return "T_regdictionary",
        3770 => return "T__regdictionary",
        3802 => return "T_jsonb",
        3807 => return "T__jsonb",
        3831 => return "T_anyrange",
        3838 => return "T_event_trigger",
        3904 => return "T_int4range",
        3905 => return "T__int4range",
        3906 => return "T_numrange",
        3907 => return "T__numrange",
        3908 => return "T_tsrange",
        3909 => return "T__tsrange",
        3910 => return "T_tstzrange",
        3911 => return "T__tstzrange",
        3912 => return "T_daterange",
        3913 => return "T__daterange",
        3926 => return "T_int8range",
        3927 => return "T__int8range",
        4066 => return "T_pg_shseclabel",
        4089 => return "T_regnamespace",
        4090 => return "T__regnamespace",
        4096 => return "T_regrole",
        4097 => return "T__regrole",
        else => return "unknown",
    }
}

// The oid is what PG is expecting. In some cases, we'll use that to figure
// out what to do.
pub fn bindValue(comptime T: type, oid: i32, value: anytype, buf: *buffer.Buffer, format_pos: usize) !void {
    switch (@typeInfo(T)) {
        .null => {
            // type can stay 0 (text)
            // special length of -1 indicates null, no other data for this value
            return buf.write(&.{ 255, 255, 255, 255 });
        },
        .comptime_int => switch (oid) {
            Int16.oid.decimal => {
                if (value > 32767 or value < -32768) return error.IntWontFit;
                // checked: the line above refuses a literal outside the i16 range.
                return Int16.encode(@intCast(value), buf, format_pos);
            },
            Int32.oid.decimal => {
                if (value > 2147483647 or value < -2147483648) return error.IntWontFit;
                // checked: the line above refuses a literal outside the i32 range.
                return Int32.encode(@intCast(value), buf, format_pos);
            },
            // bounded: value is a comptime_int here, so a literal that does not fit i64 is
            // a compile error rather than a runtime wrap.
            Timestamp.oid.decimal, TimestampTz.oid.decimal => return Timestamp.encode(@intCast(value), buf, format_pos),
            Numeric.oid.decimal => return Numeric.encode(@as(f64, @floatFromInt(value)), buf, format_pos),
            Char.oid.decimal => {
                if (value > 255 or value < 0) return error.IntWontFit;
                // checked: the line above refuses a literal outside 0..255.
                return Char.encode(@intCast(value), buf, format_pos);
            },
            // bounded: value is a comptime_int here, so a literal that does not fit i64 is
            // a compile error rather than a runtime wrap.
            Int64.oid.decimal, PgLSN.oid.decimal, Xid8.oid.decimal => return Int64.encode(@intCast(value), buf, format_pos),
            else => return error.BindWrongType,
        },
        .int => switch (oid) {
            Int16.oid.decimal => {
                if (value > 32767 or value < -32768) return error.IntWontFit;
                // checked: the line above refuses any value outside the i16 range.
                return Int16.encode(@intCast(value), buf, format_pos);
            },
            Int32.oid.decimal, Xid.oid.decimal => {
                if (value > 2147483647 or value < -2147483648) return error.IntWontFit;
                // checked: the line above refuses any value outside the i32 range.
                return Int32.encode(@intCast(value), buf, format_pos);
            },
            Timestamp.oid.decimal, TimestampTz.oid.decimal => return Timestamp.encode(std.math.cast(i64, value) orelse return error.IntWontFit, buf, format_pos),
            Numeric.oid.decimal => return Numeric.encode(@as(f64, @floatFromInt(value)), buf, format_pos),
            Char.oid.decimal => {
                if (value > 255 or value < 0) return error.IntWontFit;
                // checked: the line above refuses any value outside 0..255.
                return Char.encode(@intCast(value), buf, format_pos);
            },
            Int64.oid.decimal, PgLSN.oid.decimal, Xid8.oid.decimal => {
                if (value > 9223372036854775807 or value < -9223372036854775808) {
                    return error.IntWontFit;
                }
                // checked: the line above refuses any value outside the i64 range.
                return Int64.encode(@intCast(value), buf, format_pos);
            },
            else => return error.BindWrongType,
        },
        .comptime_float => switch (oid) {
            Float64.oid.decimal => return Float64.encode(@floatCast(value), buf, format_pos),
            Float32.oid.decimal => return Float32.encode(@floatCast(value), buf, format_pos),
            Numeric.oid.decimal => return Numeric.encode(value, buf, format_pos),
            else => return error.BindWrongType,
        },
        .float => switch (oid) {
            Float64.oid.decimal => return Float64.encode(@floatCast(value), buf, format_pos),
            Float32.oid.decimal => return Float32.encode(@floatCast(value), buf, format_pos),
            Numeric.oid.decimal => return Numeric.encode(value, buf, format_pos),
            else => return error.BindWrongType,
        },
        .bool => switch (oid) {
            Bool.oid.decimal => return Bool.encode(value, buf, format_pos),
            else => return error.BindWrongType,
        },
        .pointer => |ptr| switch (ptr.size) {
            .slice => {
                if (ptr.attrs.@"const") {
                    return bindSlice(oid, @as([]const ptr.child, value), buf, format_pos);
                } else {
                    return bindSlice(oid, @as([]ptr.child, value), buf, format_pos);
                }
            },
            .one => switch (@typeInfo(ptr.child)) {
                .array => {
                    const Slice = []const std.meta.Elem(ptr.child);
                    return bindSlice(oid, @as(Slice, value), buf, format_pos);
                },
                .@"struct" => switch (oid) {
                    JSON.oid.decimal => return JSON.encode(value, buf, format_pos),
                    JSONB.oid.decimal => return JSONB.encode(value, buf, format_pos),
                    else => {
                        if (ptr.child != lib.Binary) {
                            return error.CannotBindStruct;
                        }
                        buf.writeAt(&binary_encoding, format_pos);
                        try buf.writeIntBig(i32, try wireLen(value.data.len));
                        return buf.write(value.data);
                    },
                },
                else => compileHaltBindError(T),
            },
            else => compileHaltBindError(T),
        },
        .array => return bindValue(@TypeOf(&value), oid, &value, buf, format_pos),
        .@"struct" => return bindValue(@TypeOf(&value), oid, &value, buf, format_pos),
        .optional => |opt| {
            if (value) |v| {
                return bindValue(opt.child, oid, v, buf, format_pos);
            }
            // null
            return buf.write(&.{ 255, 255, 255, 255 });
        },
        .@"enum", .enum_literal => return String.encode(@tagName(value), buf, format_pos),
        else => compileHaltBindError(T),
    }
}

fn bindSlice(oid: i32, value: anytype, buf: *buffer.Buffer, format_pos: usize) !void {
    const T = @TypeOf(value);
    if (T == []u8 or T == []const u8) {
        // An empty Python sequence carries no element to take a type from, so
        // it arrives as a marker rather than as bytes and is spelled here,
        // where the parameter OID the server described is in hand. JSON and
        // JSONB want the empty JSON array; everything else — every array type
        // PostgreSQL ships, every user enum array, every array this table has
        // no entry for, and a parameter the server left untyped — wants the
        // empty array literal, which `array_in` reads as an empty array of
        // whatever element type the parameter resolved to.
        if (isEmptySequenceParam(value)) {
            switch (oid) {
                JSON.oid.decimal => return JSON.encodeBytes("[]", buf, format_pos),
                JSONB.oid.decimal => return JSONB.encodeBytes("[]", buf, format_pos),
                else => return String.encode("{}", buf, format_pos),
            }
        }
        switch (oid) {
            Bytea.oid.decimal => return Bytea.encode(value, buf, format_pos),
            // A byte slice bound here is the value's TEXT — a Python str, a
            // key from a URL — so it is read as text. UUID.encode also takes
            // sixteen raw bytes, and a sixteen-character string is sixteen
            // bytes: `abcdefghijklmnop` was bound as the UUID
            // 61626364-6566-6768-696a-6b6c6d6e6f70 and matched that row. The
            // canonical 36-character form keeps the binary encoding (same
            // value, no server-side parse); every other text goes to
            // PostgreSQL's uuid input, which reads each spelling it knows
            // (upper case, no hyphens, braces) and refuses the rest by name.
            UUID.oid.decimal => {
                if (value.len == 36) {
                    if (UUID.toBytes(value)) |bytes| return UUID.encode(&bytes, buf, format_pos) else |_| {}
                }
                return String.encode(value, buf, format_pos);
            },
            // A Python sequence goes as the JSON document written from the
            // value itself (see `SequenceParam`); every other text — a dict's
            // document, a caller's str — goes as exactly the bytes it is, and
            // PostgreSQL's json input refuses what is not JSON.
            JSONB.oid.decimal => {
                if (sequenceParamFor(value)) |s| return JSONB.encodeBytes(try s.json_document(s.context), buf, format_pos);
                return JSONB.encodeBytes(value, buf, format_pos);
            },
            JSON.oid.decimal => {
                if (sequenceParamFor(value)) |s| return JSON.encodeBytes(try s.json_document(s.context), buf, format_pos);
                return JSON.encodeBytes(value, buf, format_pos);
            },
            MacAddr.oid.decimal => return MacAddr.encode(value, buf, format_pos),
            MacAddr8.oid.decimal => return MacAddr8.encode(value, buf, format_pos),
            // A Python bool arrives as exactly "true" or "false" and takes the
            // binary encoding. Any other text is sent as text for PostgreSQL's
            // own boolean input to read — it accepts every spelling it knows
            // in any case (`TRUE`, `Yes`, `off`) and refuses the rest by name.
            // Deciding here stored FALSE for everything outside five
            // lower-case spellings, `'TRUE'` and `'garbage'` alike.
            Bool.oid.decimal => {
                if (std.mem.eql(u8, value, "true")) return Bool.encode(true, buf, format_pos);
                if (std.mem.eql(u8, value, "false")) return Bool.encode(false, buf, format_pos);
                return String.encode(value, buf, format_pos);
            },
            // A time column holds a clock reading and no zone. PostgreSQL's
            // time input reads `12:00:00+05:30` and drops the offset without a
            // word, so an aware time stored as a different instant's reading.
            // The offset is refused instead: the column should be timetz, or
            // the time made naive on purpose.
            time_oid => {
                if (timeTextHasZone(value)) {
                    return refuseBind(
                        "a time carrying a UTC offset or zone is bound to a time column, which would drop it; " ++
                            "use a timetz column, or pass a naive time",
                        .{},
                    );
                }
                if (!timeTextIsClock(value)) {
                    return refuseBind(
                        "a time column is given text that is not a clock time (a date, a zone name or a word), " ++
                            "of which PostgreSQL would keep only the clock part; pass a datetime.time",
                        .{},
                    );
                }
                return String.encode(value, buf, format_pos);
            },
            CharArray.oid.decimal => {
                // This is actually an array, and in theory we could let it fallthrough
                // to the binary-array handling. BUT, if we do that, the code won't compile
                // because it would mean T can be []u8 or []const u8, and that makes parts
                // of the code invalid. Also, encoding a char array using the text protocol
                // is going to be more efficient than encoding it using the binary protocol.
                return Encode.writeTextEncodedCharArray(value, buf, format_pos);
            },
            // Every other OID — every array type PostgreSQL ships, every user
            // enum array, an array this table has no entry for, a scalar
            // column, and a parameter the server left untyped — takes the
            // value's own bytes. A sequence parameter reaches here already
            // spelled as the array literal `{a,b}` / `{{a,b},{c,d}}`, which is
            // what `array_in` reads for ANY element type; there is no list of
            // array OIDs here because there is nothing left for one to decide.
            // Only json and jsonb (above) take the sequence's other spelling.
            else => return String.encode(value, buf, format_pos),
        }
    }

    // For now, a few types are text-encoded. This largely has to do with the fact
    // that there's no native Zig type, so a text representation lets us use PG's
    // own text->type conversion.
    if (comptime isStringArray(T)) {
        switch (oid) {
            TimestampArray.oid.decimal, NumericArray.oid.decimal => return Encode.writeTextEncodedEscapedArray(value, buf, format_pos),
            TimestampTzArray.oid.decimal, CidrArray.oid.decimal, CidrArray.inet_oid.decimal => return Encode.writeTextEncodedRawArray(value, buf, format_pos),
            MacAddrArray.oid.decimal => return MacAddrArray.encode(value, buf, format_pos),
            MacAddr8Array.oid.decimal => return MacAddr8Array.encode(value, buf, format_pos),
            else => {}, // fallthrough to binary encoding
        }
    }

    // We have an array. All arrays have the same header. We'll write this into
    // buf now. It's possible we don't support the array type, so this can still
    // fail.

    // arrays are always binary encoded (for now...)

    buf.writeAt(&binary_encoding, format_pos);

    const start_pos = buf.len();

    try buf.write(&.{
        0, 0, 0, 0, // placeholder for the length of this parameter
        0, 0, 0, 1, // number of dimensions, for now, we only support one
        0, 0, 0, 0, // bitmask of null, currently, with a single dimension, we don't have null arrays
        0, 0, 0, 0, // placeholder for the oid of each value
    });

    // where in buf, to write the OID of the values
    const oid_pos = buf.len() - 4;

    // number of values in our first (and currently only) dimension
    try buf.writeIntBig(i32, try wireLen(value.len));
    try buf.write(&.{ 0, 0, 0, 1 }); // lower bound of this demension

    const ElemT = @typeInfo(T).pointer.child;
    const ElemTT = switch (@typeInfo(ElemT)) {
        .optional => |opt| opt.child,
        else => ElemT,
    };
    switch (@typeInfo(ElemTT)) {
        .int => |int| {
            if (int.signedness == .signed) {
                switch (int.bits) {
                    16 => try Int16Array.encode(value, buf, oid_pos),
                    32 => try Int32Array.encode(value, buf, oid_pos),
                    64 => {
                        switch (oid) {
                            TimestampArray.oid.decimal => try TimestampArray.encode(value, buf, oid_pos),
                            TimestampTzArray.oid.decimal => try TimestampTzArray.encode(value, buf, oid_pos),
                            else => try Int64Array.encode(value, buf, oid_pos),
                        }
                    },
                    else => compileHaltBindError(T),
                }
            } else {
                switch (int.bits) {
                    8 => try CharArray.encodeOne(value, buf, oid_pos),
                    16 => try Int16Array.encodeUnsigned(value, buf, oid_pos),
                    32 => try Int32Array.encodeUnsigned(value, buf, oid_pos),
                    64 => try Int64Array.encodeUnsigned(value, buf, oid_pos),
                    else => compileHaltBindError(T),
                }
            }
        },
        .float => |float| {
            if (oid == NumericArray.oid.decimal) {
                try NumericArray.encode(value, buf, oid_pos);
            } else switch (float.bits) {
                32 => try Float32Array.encode(value, buf, oid_pos),
                64 => try Float64Array.encode(value, buf, oid_pos),
                else => compileHaltBindError(T),
            }
        },
        .bool => try BoolArray.encode(value, buf, oid_pos),
        .pointer => |ptr| switch (ptr.size) {
            .slice => switch (ptr.child) {
                u8 => switch (oid) {
                    StringArray.oid.decimal => try StringArray.encode(value, buf, oid_pos),
                    UUIDArray.oid.decimal => try UUIDArray.encode(value, buf, oid_pos),
                    JSONBArray.oid.decimal => try JSONBArray.encode(value, buf, oid_pos),
                    JSONArray.oid.decimal => try JSONArray.encode(value, buf, oid_pos),
                    CharArray.oid.decimal => try CharArray.encode(value, buf, oid_pos),
                    // we try this as a default to support user defined types with unknown oids
                    // (like an array of enums)
                    else => try ByteaArray.encode(value, buf, oid_pos),
                },
                else => compileHaltBindError(T),
            },
            else => compileHaltBindError(T),
        },
        .@"enum", .enum_literal => try StringArray.encodeEnum(&value, buf, oid_pos),
        .array => try bindSlice(oid, &value, buf, format_pos),
        else => compileHaltBindError(T),
    }

    // bounded: the four bytes of a big-endian i32 length prefix.
    var param_len: [4]u8 = undefined;
    // write the lenght of the parameter, -4 because for paremeters, the length
    // prefix itself isn't included.
    std.mem.writeInt(i32, &param_len, try wireLen(buf.len() - start_pos - 4), .big);
    buf.writeAt(&param_len, start_pos);
}

fn isStringArray(comptime T: type) bool {
    switch (@typeInfo(T)) {
        .pointer => |ptr| switch (ptr.size) {
            .slice => switch (ptr.child) {
                []u8, []const u8 => return true,
                else => return false,
            },
            else => return false,
        },
        else => return false,
    }
}

// Write the last part of the Bind message: telling postgresql how it should
// encode each column of the response
pub fn resultEncoding(oids: []i32, buf: *buffer.Buffer) !void {
    if (oids.len == 0) {
        return buf.write(&.{ 0, 0 }); // we are specifying 0 return types
    }

    // 2 bytes for the # of columns we're specifying + 2 bytes per column
    const space_needed = 2 + oids.len * 2;
    var view = try buf.skip(space_needed);

    // bounded: oids.len is the column count of one statement's result, which
    // PostgreSQL caps at 1664 per relation and this very message format
    // carries as an i16 — the protocol's own ceiling.
    view.writeIntBig(u16, @intCast(oids.len));
    for (oids) |oid| {
        view.write(resultEncodingFor(oid));
    }
}

/// Report the per-column result format code this driver asks PostgreSQL for.
///
/// Read back out of the Bind message tail that `resultEncoding` writes, so
/// what a caller sees is what goes on the wire rather than a second copy of
/// the same table that could drift from it. `out` must be at least as long as
/// `oids`; each entry is 0 for text and 1 for binary.
pub fn resultFormatCodes(alloc: std.mem.Allocator, oids: []i32, out: []u8) !void {
    lib.assert(out.len >= oids.len);
    // bounded: the exact size resultEncoding writes for this many columns — two bytes
    // for the count and two per column - so nothing here is sized by a guess.
    var buf = try buffer.Buffer.init(alloc, 2 + oids.len * 2);
    defer buf.deinit();
    try resultEncoding(oids, &buf);
    const msg = buf.string();
    for (0..oids.len) |i| {
        // checked: resultEncoding wrote a two-byte count followed by two bytes per OID,
        // and buf.string() is that whole message.
        out[i] = msg[2 + i * 2 + 1];
    }
}

fn compileHaltBindError(comptime T: type) noreturn {
    @compileError("cannot bind value of type " ++ @typeName(T));
}

const t = lib.testing;
test "an unnamed OID is requested in binary, so no value arrives as array text" {
    // What the enum row decoders rest on. A custom enum type and its array
    // type get their OIDs when the user creates them, so they are in no
    // compile-time table here, and `resultEncodingFor` answers binary for
    // every OID it cannot name. A value of such a column therefore arrives as
    // PostgreSQL's BINARY representation, and a binary array begins with a
    // big-endian i32 dimension count (0..6), so its first byte is 0x00. It can
    // never be the `{` of the text array literal `{a,b,c}`, which is why the
    // row decoders in db.zig have no text-array branch.
    var buf = try buffer.Buffer.init(std.testing.allocator, 64);
    defer buf.deinit();

    // Two OIDs past everything PostgreSQL ships and past everything this file
    // names: a user enum and its array.
    // bounded: two OIDs written out here in full; no length from outside reaches it.
    var unknown = [_]i32{ 987654, 987655 };
    try resultEncoding(&unknown, &buf);
    try std.testing.expectEqualSlices(
        u8,
        &([_]u8{ 0, 2 } ++ binary_encoding ++ binary_encoding),
        buf.string(),
    );
}

test "a type that declares text encoding is selected, and its column is requested in text" {
    // `String` is the only type in this file whose `encoding` is not binary,
    // so it is the whole observable surface of the selection loop: if the loop
    // matches nothing, a `text` column still comes back requested in binary
    // and every other assertion in this file still passes. Selecting with
    // `@hasField` did exactly that — an `oid` here is a `pub const`, not a
    // struct field — and the per-type `encoding` declarations had no effect on
    // any Bind message this driver sent.
    var buf = try buffer.Buffer.init(std.testing.allocator, 64);
    defer buf.deinit();

    // bounded: one OID written out here in full; no length from outside reaches it.
    var text_oid = [_]i32{String.oid.decimal};
    try resultEncoding(&text_oid, &buf);
    try std.testing.expectEqualSlices(u8, &([_]u8{ 0, 1 } ++ text_encoding), buf.string());

    // A neighbouring type that declares binary still gets binary, so the loop
    // is reading each type's own declaration rather than answering text to
    // everything it matches.
    buf.reset();
    // bounded: two OIDs written out here in full; no length from outside reaches it.
    var mixed = [_]i32{ Int32.oid.decimal, String.oid.decimal };
    try resultEncoding(&mixed, &buf);
    try std.testing.expectEqualSlices(
        u8,
        &([_]u8{ 0, 2 } ++ binary_encoding ++ text_encoding),
        buf.string(),
    );

    // And the types that carry their `oid`/`encoding` as PUBLIC declarations
    // in their own files are reached by the same loop.
    buf.reset();
    // bounded: two OIDs written out here in full; no length from outside reaches it.
    var imported = [_]i32{ Numeric.oid.decimal, Cidr.oid.decimal };
    try resultEncoding(&imported, &buf);
    try std.testing.expectEqualSlices(
        u8,
        &([_]u8{ 0, 2 } ++ binary_encoding ++ binary_encoding),
        buf.string(),
    );
}

test "UUID: toString" {
    try t.expectError(error.InvalidUUID, UUID.toString(&.{ 73, 190, 142, 9, 170, 250, 176, 16, 73, 21 }));

    const s = try UUID.toString(&.{ 183, 204, 40, 47, 236, 67, 73, 190, 142, 9, 170, 250, 176, 16, 73, 21 });
    try t.expectString("b7cc282f-ec43-49be-8e09-aafab0104915", &s);
}

test "UUIDArray: an element is uuid text; sixteen bytes are not a uuid, other spellings are refused by name" {
    var buf = try buffer.Buffer.init(std.testing.allocator, 128);
    defer buf.deinit();

    // The canonical form (either case) binds as its sixteen binary bytes.
    try buf.write(&.{ 0, 0, 0, 0 });
    // bounded: two elements written out here in full.
    const good: []const []const u8 = &.{ "166b4751-d702-4fb9-9a2a-cd6b69ed18d7", "166B4751-D702-4FB9-9A2A-CD6B69ED18D6" };
    try UUIDArray.encode(good, &buf, 0);
    try t.expectSlice(u8, &UUID.oid.encoded, buf.string()[0..4]);
    try t.expectSlice(
        u8,
        &([_]u8{ 0, 0, 0, 16, 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 215 } ++
            [_]u8{ 0, 0, 0, 16, 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 214 }),
        buf.string()[4..],
    );

    // Sixteen characters were taken as the raw value and bound as
    // 61626364-6566-6768-696a-6b6c6d6e6f70; they are text that is not a uuid.
    buf.reset();
    try buf.write(&.{ 0, 0, 0, 0 });
    const sixteen: []const []const u8 = &.{"abcdefghijklmnop"};
    try t.expectError(error.InvalidUUID, UUIDArray.encode(sixteen, &buf, 0));

    // Sixteen raw bytes are not accepted either: the element is text.
    buf.reset();
    try buf.write(&.{ 0, 0, 0, 0 });
    const raw: []const []const u8 = &.{&.{ 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 215 }};
    try t.expectError(error.InvalidUUID, UUIDArray.encode(raw, &buf, 0));

    // Spellings PostgreSQL's text input would read are refused by name here:
    // a binary array element has no text form to fall back to.
    for ([_][]const u8{ "166b4751d7024fb99a2acd6b69ed18d7", "{166b4751-d702-4fb9-9a2a-cd6b69ed18d7}", "", "166b4751-d702-4fb9-9a2a-cd6b69ed18dg" }) |bad| {
        buf.reset();
        try buf.write(&.{ 0, 0, 0, 0 });
        const one: []const []const u8 = &.{bad};
        try t.expectError(error.InvalidUUID, UUIDArray.encode(one, &buf, 0));
    }

    // A null element of an optional array is still a null.
    buf.reset();
    try buf.write(&.{ 0, 0, 0, 0 });
    const with_null: []const ?[]const u8 = &.{ null, "166b4751-d702-4fb9-9a2a-cd6b69ed18d7" };
    try UUIDArray.encode(with_null, &buf, 0);
    try t.expectSlice(
        u8,
        &([_]u8{ 255, 255, 255, 255 } ++ [_]u8{ 0, 0, 0, 16, 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 215 }),
        buf.string()[4..],
    );
}

test "UUID: toBytes" {
    try t.expectError(error.InvalidUUID, UUID.toBytes(""));

    {
        const s = try UUID.toBytes("166B4751-D702-4FB9-9A2A-CD6B69ED18D6");
        try t.expectSlice(u8, &.{ 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 214 }, &s);
    }

    {
        const s = try UUID.toBytes("166b4751-d702-4fb9-9a2a-cd6b69ed18d7");
        try t.expectSlice(u8, &.{ 22, 107, 71, 81, 215, 2, 79, 185, 154, 42, 205, 107, 105, 237, 24, 215 }, &s);
    }
}

// Wave1-A residual: fixed-width decodeKnown must not over-read a wire field that
// is shorter than the type width. On a too-short slice each returns a sentinel;
// on a full-width slice it decodes normally. (In ReleaseSafe an over-read would
// panic, so these truncated cases are the regression guard.)
test "decodeKnown: truncated fixed-width buffers return sentinel (no OOB)" {
    // too-short → sentinel, never touches out-of-range bytes
    try std.testing.expectEqual(@as(u8, 0), Char.decodeKnown(&.{}));
    try std.testing.expectEqual(@as(i16, 0), Int16.decodeKnown(&.{}));
    try std.testing.expectEqual(@as(i16, 0), Int16.decodeKnown(&.{0x01}));
    try std.testing.expectEqual(@as(i32, 0), Int32.decodeKnown(&.{ 0x01, 0x02, 0x03 }));
    try std.testing.expectEqual(@as(i64, 0), Int64.decodeKnown(&.{ 1, 2, 3, 4, 5, 6, 7 }));
    try std.testing.expectEqual(@as(f32, 0), Float32.decodeKnown(&.{ 1, 2, 3 }));
    try std.testing.expectEqual(@as(f64, 0), Float64.decodeKnown(&.{1}));
    try std.testing.expectEqual(false, Bool.decodeKnown(&.{}));
    try std.testing.expectEqual(@as(i64, Timestamp.us_from_epoch_to_y2k), Timestamp.decodeKnown(&.{ 1, 2, 3 }));

    // full-width → normal decode still works
    try std.testing.expectEqual(@as(u8, 0x7a), Char.decodeKnown(&.{0x7a}));
    try std.testing.expectEqual(@as(i16, 0x0102), Int16.decodeKnown(&.{ 0x01, 0x02 }));
    try std.testing.expectEqual(@as(i32, 0x01020304), Int32.decodeKnown(&.{ 0x01, 0x02, 0x03, 0x04 }));
    try std.testing.expectEqual(@as(i64, 0x0102030405060708), Int64.decodeKnown(&.{ 1, 2, 3, 4, 5, 6, 7, 8 }));
    try std.testing.expectEqual(true, Bool.decodeKnown(&.{1}));
    try std.testing.expectEqual(false, Bool.decodeKnown(&.{0}));
}
