//! THE bounds rule, for every buffer in this extension written from outside
//! the process.
//!
//! All input is user controlled and can be anything at any time anywhere. Every
//! byte that reaches a native function came from somewhere this process does
//! not control: the request line, a header name or value, a cookie, the query
//! string, a multipart part and its filename, a JSON document, SQL text and its
//! parameters, a row and a column name the database sent back, template source,
//! a template context value, a WebSocket frame and its close reason, a route
//! pattern, an env knob, a Python `str` and the `Py_ssize_t` that came with it.
//! None of those have a length this process chooses.
//!
//! The rule is one sentence:
//!
//!     A buffer written from outside the process is either sized from the
//!     input with an explicit ceiling — above which the call is REFUSED, never
//!     truncated — or it grows; a fixed stack buffer is allowed only when its
//!     bound is provable from a constant already enforced upstream, and it says
//!     so.
//!
//! Three clauses, each of which was learned the hard way:
//!
//! **Refused, never truncated.** Truncation is the dangerous answer, not the
//! safe one. A response-cache key that silently loses its tail is two different
//! requests sharing one cached answer — the request for your row served from
//! somebody else's. A header value cut at 512 bytes is a different header than
//! the one the client sent, and every decision downstream is made on the wrong
//! one. Whatever a caller asked for that will not fit, the honest answer is
//! that it will not fit: a unified-error refusal on the wire
//! (`server.sendErrorResponse`), a `ValueError` across the FFI
//! (`py.setValueError`), or the operation skipped in a way the caller can see.
//!
//! **An explicit ceiling.** "Size it from the input" alone is an allocator
//! pointed at an attacker's integer. Every growth path needs a number above
//! which the answer is no, chosen for the thing being held rather than for the
//! machine's patience.
//!
//! **And it says so.** A fixed stack buffer whose bound really is provable —
//! an IPv6 address is at most 45 characters, an HTTP date is exactly 29, a
//! decimal `u64` is at most 20 digits — is correct and fast and should stay.
//! What it must not be is silent, because the next reader cannot tell a proven
//! bound from an assumed one, and neither could the author of the 512-byte
//! array that a 594-byte cache key was written into. So it carries
//! `// bounded: <why the length cannot exceed N>` in its own function, and
//! `scripts/check_native_bounds.py` enumerates every site that does not.
//!
//! This module provides the two things the fixes need: a writer over a fixed
//! buffer that reports overflow as an error instead of quietly writing less,
//! and a size cast that fails instead of wrapping.

const std = @import("std");

/// What a bound refuses with. `Overflow` is `std.math`'s spelling and is reused
/// so `std.math.cast`-shaped code composes; `NoSpace` is `std.fmt`'s, for the
/// same reason.
pub const BoundError = error{
    /// The input does not fit the buffer and the buffer cannot grow. The
    /// caller must refuse — not write less.
    NoSpace,
    /// A length or count did not survive the conversion to its destination
    /// type. Reported where the value arrives, not where it is used.
    Overflow,
};

/// A writer over a caller-owned fixed buffer that REFUSES rather than
/// truncates.
///
/// The failure mode this exists to remove: code that builds a key or a header
/// with a sequence of appends, each one clamped with `@min(remaining, part.len)`
/// so no append ever writes out of bounds, and which therefore produces a
/// perfectly well-formed SHORTER string when the input is long. Nothing
/// crashes, nothing logs, and two different inputs now produce one output.
///
/// Every method here returns `BoundError.NoSpace` the moment the write would
/// not fit, and `written()` is only meaningful on a builder that never
/// returned one — so the caller has to decide what "does not fit" means for it
/// (answer from the database instead of the cache, refuse the request, skip the
/// optional header) rather than being handed a plausible-looking truncation.
pub const Builder = struct {
    buf: []u8,
    len: usize = 0,

    pub fn init(buf: []u8) Builder {
        return .{ .buf = buf };
    }

    /// The bytes written so far. Valid only if no method returned an error.
    pub fn written(self: *const Builder) []const u8 {
        return self.buf[0..self.len];
    }

    pub fn remaining(self: *const Builder) usize {
        return self.buf.len - self.len;
    }

    pub fn append(self: *Builder, bytes: []const u8) BoundError!void {
        if (bytes.len > self.remaining()) return BoundError.NoSpace;
        @memcpy(self.buf[self.len .. self.len + bytes.len], bytes);
        self.len += bytes.len;
    }

    pub fn appendByte(self: *Builder, byte: u8) BoundError!void {
        if (self.remaining() == 0) return BoundError.NoSpace;
        self.buf[self.len] = byte;
        self.len += 1;
    }

    /// `std.fmt` into the tail of the buffer. `bufPrint`'s own `NoSpace` is
    /// this module's `NoSpace`, so a format that does not fit refuses exactly
    /// like an append that does not fit.
    pub fn print(self: *Builder, comptime fmt: []const u8, args: anytype) BoundError!void {
        const out = std.mem.print(self.buf[self.len..], fmt, args) catch
            return BoundError.NoSpace;
        self.len += out.len;
    }

    /// Append and NUL-terminate, returning the sentinel slice a C API wants.
    /// The NUL costs a byte of the budget, which is exactly why it is counted
    /// here rather than left for each caller to remember.
    pub fn appendZ(self: *Builder, bytes: []const u8) BoundError![:0]const u8 {
        if (bytes.len + 1 > self.remaining()) return BoundError.NoSpace;
        const start = self.len;
        @memcpy(self.buf[self.len .. self.len + bytes.len], bytes);
        self.len += bytes.len;
        self.buf[self.len] = 0;
        self.len += 1;
        return self.buf[start .. self.len - 1 :0];
    }
};

/// Copy `src` into `dest` or refuse. The one-line form of the rule for the
/// common `@memcpy(&buf, src)` that assumed `src` was short enough.
pub fn copyExact(dest: []u8, src: []const u8) BoundError![]u8 {
    if (src.len > dest.len) return BoundError.NoSpace;
    @memcpy(dest[0..src.len], src);
    return dest[0..src.len];
}

/// A size cast that fails instead of wrapping.
///
/// `@intCast` on a value that came from outside the process is a promise the
/// caller cannot keep: in a Debug build it panics and in ReleaseFast it wraps,
/// so a length of 2^32 becomes a length of 0 and the bounds check two lines
/// later passes. `std.math.cast` returns null on the values `@intCast` would
/// have been wrong about; this names the failure so it can be propagated with
/// the rest.
pub fn castSize(comptime T: type, value: anytype) BoundError!T {
    return std.math.cast(T, value) orelse BoundError.Overflow;
}

/// `value` if it is at most `ceiling`, otherwise a refusal.
///
/// For the "size the allocation from the input" case: the input chooses the
/// size, this chooses whether the input is allowed to. Returning an error
/// rather than `@min(value, ceiling)` is the whole point — a clamp here is a
/// truncation one frame later.
pub fn withinCeiling(value: usize, ceiling: usize) BoundError!usize {
    if (value > ceiling) return BoundError.NoSpace;
    return value;
}

test "Builder refuses rather than truncating" {
    var buf: [8]u8 = undefined;
    var b = Builder.init(&buf);
    try b.append("abcd");
    try std.testing.expectError(BoundError.NoSpace, b.append("efghi"));
    // The failed append wrote nothing: a refusal leaves no partial state.
    try std.testing.expectEqualStrings("abcd", b.written());
    try b.append("efgh");
    try std.testing.expectEqualStrings("abcdefgh", b.written());
    try std.testing.expectError(BoundError.NoSpace, b.appendByte('x'));
}

test "Builder.print refuses a format that does not fit" {
    var buf: [8]u8 = undefined;
    var b = Builder.init(&buf);
    try b.print("{d}", .{12345});
    try std.testing.expectError(BoundError.NoSpace, b.print("{d}", .{1234567}));
    try std.testing.expectEqualStrings("12345", b.written());
}

test "appendZ counts the NUL against the budget" {
    var buf: [4]u8 = undefined;
    var b = Builder.init(&buf);
    try std.testing.expectError(BoundError.NoSpace, b.appendZ("abcd"));
    const z = try b.appendZ("abc");
    try std.testing.expectEqualStrings("abc", z);
    try std.testing.expectEqual(@as(u8, 0), buf[3]);
}

test "castSize fails where intCast would wrap" {
    try std.testing.expectEqual(@as(u16, 5), try castSize(u16, @as(u64, 5)));
    try std.testing.expectError(BoundError.Overflow, castSize(u16, @as(u64, 65536)));
    try std.testing.expectError(BoundError.Overflow, castSize(u32, @as(i64, -1)));
}

test "withinCeiling refuses instead of clamping" {
    try std.testing.expectEqual(@as(usize, 10), try withinCeiling(10, 16));
    try std.testing.expectError(BoundError.NoSpace, withinCeiling(17, 16));
}

test "copyExact refuses a source longer than the destination" {
    var dest: [4]u8 = undefined;
    try std.testing.expectEqualStrings("abc", try copyExact(&dest, "abc"));
    try std.testing.expectError(BoundError.NoSpace, copyExact(&dest, "abcde"));
}
