//! Comptime byte-string repetition — what `"ab" ** n` produced before Zig
//! 0.17 removed array multiplication: a NUL-terminated array of `unit`
//! repeated `n` times, so it concatenates with `++` and coerces to
//! `[]const u8` / `[:0]const u8` exactly as the literal form did. A single
//! element of any other type is `@splat(v)` with a known result type; this is
//! only for byte strings (hostile-length test inputs, mostly).
//!
//! Its own module (imported as `repeat`) so the root, `pg` and `validator`
//! modules share one definition.

const std = @import("std");

pub fn repeat(comptime unit: []const u8, comptime n: usize) *const [unit.len * n:0]u8 {
    return comptime blk: {
        @setEvalBranchQuota(unit.len * n + 1000);
        var out: [unit.len * n:0]u8 = undefined;
        for (0..n) |i| @memcpy(out[i * unit.len ..][0..unit.len], unit);
        const final = out;
        break :blk &final;
    };
}

test "repeat matches the removed array multiplication" {
    try std.testing.expectEqualStrings("ababab", repeat("ab", 3));
    try std.testing.expectEqual(@as(usize, 0), repeat("x", 0).len);
    const joined = "<" ++ repeat("z", 4) ++ ">";
    try std.testing.expectEqualStrings("<zzzz>", joined);
    const sentinel: [:0]const u8 = repeat("q", 2);
    try std.testing.expectEqual(@as(u8, 0), sentinel[sentinel.len]);
}
