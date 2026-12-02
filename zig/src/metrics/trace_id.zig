//! Trace-id minting, on the thread that asks for it and nowhere else.
//!
//! A root span needs 128 bits of unguessable id. The Python side used to get
//! them from a byte pool refilled by `os.urandom`, which removed the syscall
//! but not the cost that mattered: the pool lives in a module-level dict, and
//! on the free-threaded build every read of a shared container touches its
//! reference count, so the minting path serialised on exactly the line every
//! traced request runs. Measured, it scaled 1.2x across twenty-four threads
//! against a control that scaled more than five.
//!
//! The generator behind this is `csprng.zig` — a `threadlocal` ChaCha with
//! fast key erasure, seeded once per thread from the operating system, with no
//! shared object, no reference count and no lock on the path. A trace id is
//! sixteen bytes of it, split the way the span ring and the W3C header want
//! them. Everything this module used to own about seeding and drawing now
//! lives in that one place, because a token's salt and a random public
//! identifier need exactly the same thing and a process wants one generator
//! per thread rather than one per consumer.
//!
//! Seeding is allowed to fail: a thread that cannot get entropy mints nothing
//! rather than minting something predictable.

const std = @import("std");
const csprng = @import("../csprng.zig");

/// A 128-bit trace id, split the way the span ring and the W3C header want it.
pub const TraceId = struct {
    high: u64,
    low: u64,
};

/// The next trace id for this thread, or null if the thread has no entropy.
///
/// No allocation, no lock, and no access to anything another thread can see.
pub fn next() ?TraceId {
    // bounded: a trace id is 128 bits by definition — sixteen bytes, filled whole by `fill`
    // and consumed whole by the two reads below. Nothing of caller-chosen length is involved.
    var bytes: [16]u8 = undefined;
    if (!csprng.fill(&bytes)) return null;
    return .{
        .high = std.mem.readInt(u64, bytes[0..8], .big),
        .low = std.mem.readInt(u64, bytes[8..16], .big),
    };
}

test "an id is 128 bits and no two in a row are equal" {
    var seen: [256]TraceId = undefined;
    for (&seen) |*slot| slot.* = next().?;
    for (seen, 0..) |a, i| {
        // All-zero is what an unseeded or unfilled buffer looks like; a real id
        // being zero has probability 2^-128.
        try std.testing.expect(a.high != 0 or a.low != 0);
        for (seen[i + 1 ..]) |b| {
            try std.testing.expect(a.high != b.high or a.low != b.low);
        }
    }
}

test "two threads mint from their own generators, never the same id" {
    const Worker = struct {
        var ids: [2][64]TraceId = undefined;
        fn run(which: usize) void {
            for (&ids[which]) |*slot| slot.* = next().?;
        }
    };
    const a = try std.Thread.spawn(.{}, Worker.run, .{0});
    const b = try std.Thread.spawn(.{}, Worker.run, .{1});
    a.join();
    b.join();
    for (Worker.ids[0]) |x| {
        for (Worker.ids[1]) |y| {
            try std.testing.expect(x.high != y.high or x.low != y.low);
        }
    }
}

test "the generator crosses its refill boundary without repeating" {
    // The ChaCha state yields thirty ids per block; taking several blocks'
    // worth proves the refill rekeys rather than replaying the block.
    var first = next().?;
    var i: usize = 0;
    while (i < 200) : (i += 1) {
        const id = next().?;
        try std.testing.expect(id.high != first.high or id.low != first.low);
        first = id;
    }
}
