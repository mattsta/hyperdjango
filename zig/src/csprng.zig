//! Cryptographic random bytes, from the asking thread's own generator.
//!
//! Every unguessable value the platform mints per request comes from here: a
//! token's salt, a random public identifier, the padding that hides a payload's
//! size, a trace id. All of them used to come from the operating system one
//! call at a time — `secrets.token_bytes`, which is `os.urandom`, which is a
//! syscall — and the syscall is not the part that hurts. Measured across
//! twenty-four threads, eight random bytes per call held thirteen per cent of
//! the machine's own control and lost throughput as threads were added: the
//! kernel's entropy path is a shared resource and asking it per token
//! serialises exactly the line every signed cookie and every API key runs.
//!
//! The generator here is a `threadlocal`. No other thread can reach it, so
//! there is no lock, no reference count and no shared state anywhere on the
//! path, and there is no syscall at all after the one that seeds the thread.
//! ChaCha with fast key erasure: each block overwrites the key that produced
//! it, so bytes a thread handed out earlier cannot be recovered from its later
//! state. That is the same generator and the same property trace-id minting
//! already runs on — this module is where it lives, and `metrics/trace_id.zig`
//! is one caller of it.
//!
//! What a caller is promised, because a salt depends on it: every byte handed
//! out is fresh output of a cryptographic generator seeded from the operating
//! system, no byte is ever handed out twice, and no output reveals anything
//! about any other — across calls on one thread and across threads, since two
//! threads hold independently seeded generators.
//!
//! Seeding is allowed to fail. A thread the operating system will not give
//! entropy to produces nothing rather than producing something predictable:
//! a guessable salt is worse than a token that was not minted.

const std = @import("std");
const py = @import("py.zig");
const c = py.c;

const Csprng = std.Random.DefaultCsprng;

/// This thread's generator, and whether it has been seeded. Reached by its own
/// thread and by nobody else, which is the whole point of the module.
threadlocal var rng: Csprng = undefined;
threadlocal var seeded: bool = false;

/// Fill `buf` from the operating system's entropy source.
///
/// Three routes because the platforms differ in which one exists, resolved at
/// compile time: `arc4random_buf` on Darwin and the BSDs, `getrandom` where
/// libc exposes it, and `/dev/urandom` for anything else. Returns false rather
/// than filling `buf` with anything it did not get from the OS.
fn osEntropy(buf: []u8) bool {
    if (@TypeOf(std.c.arc4random_buf) != void) {
        std.c.arc4random_buf(buf.ptr, buf.len);
        return true;
    }
    if (@TypeOf(std.c.getrandom) != void) {
        var filled: usize = 0;
        while (filled < buf.len) {
            const rc = std.c.getrandom(buf.ptr + filled, buf.len - filled, 0);
            if (rc <= 0) return false;
            // checked: getrandom returns the byte count it wrote, which is positive here and
            // never more than the length it was given.
            filled += @intCast(rc);
        }
        return true;
    }
    // The raw layer, not the std.posix wrappers: those assert `unreachable` on
    // errno values they did not expect, and a generator that cannot seed must
    // report that rather than abort the process.
    const fd = std.c.open("/dev/urandom", .{ .ACCMODE = .RDONLY });
    if (fd < 0) return false;
    defer _ = std.c.close(fd);
    var filled: usize = 0;
    while (filled < buf.len) {
        const n = std.c.read(fd, buf.ptr + filled, buf.len - filled);
        if (n <= 0) return false;
        // checked: read returns the byte count it wrote, positive here and never more than
        // the length it was given.
        filled += @intCast(n);
    }
    return true;
}

/// Seed this thread's generator if it has not been seeded. Returns false when
/// the operating system would not give entropy, which is the one condition
/// under which this module refuses to produce anything.
fn ensureSeeded() bool {
    if (seeded) return true;
    var seed: [Csprng.secret_seed_length]u8 = undefined;
    if (!osEntropy(&seed)) return false;
    rng = Csprng.init(seed);
    // The seed has been absorbed into the generator state; it does not need to
    // stay on this stack frame.
    std.crypto.secureZero(u8, &seed);
    seeded = true;
    return true;
}

/// Fill `buf` with this thread's next bytes. Returns false only when the
/// operating system would not seed this thread, in which case `buf` is
/// untouched.
pub fn fill(buf: []u8) bool {
    if (!ensureSeeded()) return false;
    rng.fill(buf);
    return true;
}

/// The most bytes one call will produce.
///
/// This is a ceiling on a SINGLE call, not on how much randomness a process may
/// draw — a caller that wants more asks again, and the generator is the same
/// one. It exists because the count crosses the FFI as a caller's integer and
/// the fill runs on a fixed buffer: the widest real request is a token payload
/// padded to its largest bucket, which is under four kilobytes, and refusing
/// past this is how a wrong or hostile count becomes an error rather than a
/// buffer this module has to size for it.
pub const MAX_RANDOM_BYTES: usize = 4096;

/// random_bytes_native(n: int) -> bytes
///
/// `n` cryptographically random bytes from this thread's own generator.
///
/// Raises `ValueError` for a negative count or one above `MAX_RANDOM_BYTES`,
/// and `RuntimeError` when the operating system would not seed this thread —
/// which is the one case where the honest answer is no bytes at all, since the
/// caller is minting a salt or an identifier that has to be unguessable.
pub fn py_random_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var want: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "n", &want) == 0) return null;
    if (want < 0) {
        py.setValueError("random_bytes: a count of {d} is negative", .{want});
        return null;
    }
    // checked: the branch above refused every negative value, so this is a non-negative
    // Py_ssize_t widening into usize.
    const n: usize = @intCast(want);
    if (n > MAX_RANDOM_BYTES) {
        py.setValueError(
            "random_bytes: {d} bytes exceeds the {d}-byte per-call limit",
            .{ n, MAX_RANDOM_BYTES },
        );
        return null;
    }
    if (n == 0) return py.newBytes(&.{});

    // bounded: MAX_RANDOM_BYTES, which the refusal above is past.
    var buf: [MAX_RANDOM_BYTES]u8 = undefined;
    if (!fill(buf[0..n])) {
        py.setError("random_bytes: the operating system provided no entropy for this thread", .{});
        return null;
    }
    const out = py.newBytes(buf[0..n]);
    // The bytes now live in the object the caller gets; there is no reason for
    // a copy of a salt to stay on this stack frame.
    std.crypto.secureZero(u8, buf[0..n]);
    return out;
}

/// The unit float a 64-bit draw maps to: its top 53 bits over 2^53, so every
/// value is a multiple of 2^-53 in [0, 1) — the grid `random.random` draws on,
/// and exactly representable because a double's mantissa is 53 bits wide.
pub fn unitFromBits(bits: u64) f64 {
    // checked: a u64 shifted right by 11 keeps its top 53 bits, and a double
    // represents every integer that wide exactly.
    const top: f64 = @floatFromInt(bits >> 11);
    return top * 0x1.0p-53;
}

/// random_unit_native() -> float
///
/// A float in [0.0, 1.0) with 53 random bits from this thread's own generator,
/// in one call: the draw a jittered backoff or a cache's early-expiry decision
/// makes on every hit. Building it in Python took seven random bytes and an
/// `int.from_bytes` looked up on the int type per draw; here nothing is looked
/// up and nothing but the returned float is allocated.
///
/// Raises `RuntimeError` when the operating system would not seed this thread.
pub fn py_random_unit(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // bounded: one u64 draw, a fixed eight bytes whatever the caller passed (it passes nothing).
    var raw: [8]u8 = undefined;
    if (!fill(&raw)) {
        py.setError("random_unit: the operating system provided no entropy for this thread", .{});
        return null;
    }
    const unit = unitFromBits(std.mem.readInt(u64, &raw, .big));
    std.crypto.secureZero(u8, &raw);
    return c.PyFloat_FromDouble(unit);
}

const urlsafe = std.base64.url_safe_no_pad.Encoder;

/// The longest string `token_urlsafe_native` returns: the unpadded encoding of
/// `MAX_RANDOM_BYTES`.
pub const MAX_URLSAFE_CHARS: usize = urlsafe.calcSize(MAX_RANDOM_BYTES);

/// token_urlsafe_native(n: int) -> str
///
/// `n` random bytes from this thread's own generator as unpadded URL-safe
/// base64 — the alphabet and length `secrets.token_urlsafe` produces (43
/// characters for 32 bytes) — built in one call. The Python composition this
/// replaces encoded through `base64.urlsafe_b64encode`, which reads a
/// module-level translation table in the standard library on every call: one
/// ordinary object every minting thread took a reference on.
///
/// Refuses the counts `random_bytes_native` refuses, with the same errors.
pub fn py_token_urlsafe(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var want: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "n", &want) == 0) return null;
    if (want < 0) {
        py.setValueError("token_urlsafe: a count of {d} is negative", .{want});
        return null;
    }
    // checked: the branch above refused every negative value, so this is a non-negative
    // Py_ssize_t widening into usize.
    const n: usize = @intCast(want);
    if (n > MAX_RANDOM_BYTES) {
        py.setValueError(
            "token_urlsafe: {d} bytes exceeds the {d}-byte per-call limit",
            .{ n, MAX_RANDOM_BYTES },
        );
        return null;
    }
    // bounded: MAX_RANDOM_BYTES, which the refusal above is past.
    var raw: [MAX_RANDOM_BYTES]u8 = undefined;
    if (!fill(raw[0..n])) {
        py.setError("token_urlsafe: the operating system provided no entropy for this thread", .{});
        return null;
    }
    // bounded: MAX_URLSAFE_CHARS, the encoding of MAX_RANDOM_BYTES, which n is at most.
    var text: [MAX_URLSAFE_CHARS]u8 = undefined;
    const encoded = urlsafe.encode(&text, raw[0..n]);
    std.crypto.secureZero(u8, raw[0..n]);
    const out = py.newString(encoded);
    std.crypto.secureZero(u8, text[0..encoded.len]);
    return out;
}

test "a unit draw is on the 2^-53 grid in [0, 1) at both ends" {
    try std.testing.expectEqual(@as(f64, 0.0), unitFromBits(0));
    // All ones is the largest draw: one grid step below 1.0, never 1.0 itself.
    const top = unitFromBits(std.math.maxInt(u64));
    try std.testing.expect(top < 1.0);
    try std.testing.expectEqual(1.0 - 0x1.0p-53, top);
    // The low eleven bits are discarded, the twelfth is the smallest step.
    try std.testing.expectEqual(@as(f64, 0.0), unitFromBits(0x7FF));
    try std.testing.expectEqual(0x1.0p-53, unitFromBits(0x800));
}

test "the url-safe ceiling is the encoding of the largest draw" {
    try std.testing.expectEqual(@as(usize, 43), urlsafe.calcSize(32));
    try std.testing.expectEqual((MAX_RANDOM_BYTES * 4 + 2) / 3, MAX_URLSAFE_CHARS);
}

test "a fill is the length asked for and no two fills repeat" {
    var seen: [64][16]u8 = undefined;
    for (&seen) |*slot| try std.testing.expect(fill(slot));
    for (seen, 0..) |a, i| {
        // All-zero is what an unseeded or unfilled buffer looks like; sixteen
        // real random bytes being zero has probability 2^-128.
        try std.testing.expect(!std.mem.allEqual(u8, &a, 0));
        for (seen[i + 1 ..]) |b| try std.testing.expect(!std.mem.eql(u8, &a, &b));
    }
}

test "a fill writes exactly its slice and nothing past it" {
    // One byte over the requested length must come back untouched: the
    // generator is handed a slice and the count is the caller's.
    var buf: [8]u8 = @splat(0xAA);
    try std.testing.expect(fill(buf[0..4]));
    try std.testing.expectEqual(@as(u8, 0xAA), buf[4]);
    try std.testing.expectEqual(@as(u8, 0xAA), buf[7]);
}

test "a zero-length fill is legal and touches nothing" {
    var buf: [4]u8 = @splat(0x5A);
    try std.testing.expect(fill(buf[0..0]));
    try std.testing.expectEqual(@as(u8, 0x5A), buf[0]);
}

test "the generator crosses its refill boundary without repeating" {
    // The ChaCha state yields a fixed number of bytes per block; drawing well
    // past one block proves the refill rekeys rather than replaying the block.
    var prev: [32]u8 = undefined;
    try std.testing.expect(fill(&prev));
    var i: usize = 0;
    while (i < 400) : (i += 1) {
        var next: [32]u8 = undefined;
        try std.testing.expect(fill(&next));
        try std.testing.expect(!std.mem.eql(u8, &prev, &next));
        prev = next;
    }
}

test "two threads draw from their own generators, never the same bytes" {
    const Worker = struct {
        var drawn: [2][64][16]u8 = undefined;
        fn run(which: usize) void {
            for (&drawn[which]) |*slot| _ = fill(slot);
        }
    };
    const a = try std.Thread.spawn(.{}, Worker.run, .{0});
    const b = try std.Thread.spawn(.{}, Worker.run, .{1});
    a.join();
    b.join();
    for (Worker.drawn[0]) |x| {
        for (Worker.drawn[1]) |y| try std.testing.expect(!std.mem.eql(u8, &x, &y));
    }
}

test "a full-size draw fills the whole per-call ceiling" {
    // The largest buffer the FFI entry point will ever hand `fill`, one over
    // which is the refusal rather than a short answer.
    var buf: [MAX_RANDOM_BYTES]u8 = undefined;
    try std.testing.expect(fill(&buf));
    try std.testing.expect(!std.mem.allEqual(u8, &buf, 0));
    // The tail is as random as the head: a generator that filled only its
    // first block would leave this zero.
    try std.testing.expect(!std.mem.allEqual(u8, buf[MAX_RANDOM_BYTES - 64 ..], 0));
}
