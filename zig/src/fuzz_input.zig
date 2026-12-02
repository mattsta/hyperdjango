//! The byte string a `std.testing.fuzz` test is given, for the fuzz tests
//! that take bytes: replay a concrete corpus entry verbatim (`smith.in`), or
//! draw an arbitrary-length byte string while actively fuzzing (`in == null`).
//! `buf` backs the active-fuzz draw and must outlive the returned slice.
const std = @import("std");

pub fn fuzzInput(smith: *std.testing.Smith, buf: []u8) []const u8 {
    if (smith.in) |in| return in;
    return buf[0..smith.sliceWithHash(buf, 0)];
}
