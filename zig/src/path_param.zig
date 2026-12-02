// path_param.zig — what each path converter accepts, stated once.
//
// A route pattern declares a converter per parameter (`{id:int}`, `{on:bool}`,
// `{pk:uuid}`), and a captured segment that does not read as that converter
// does not MATCH the route: the request gets the answer an unmatched path gets
// (the unified 404), never a value the converter could not have produced. The
// native HTTP server, the native WebSocket upgrade gate and the Python router
// (`_router_resolve`, which serves ASGI dispatch and the TestClient) all judge
// a segment through this file, so the three can never disagree about which
// text names a route.
//
// The grammars, all ASCII and case-sensitive except uuid's hex digits:
//
//   int    [+-]?[0-9]+ whose value fits a signed 64-bit integer. A sign is
//          accepted and leading zeros are accepted (`007` is 7) — both are what
//          `int(text)` read before and what applications route on. Whitespace,
//          digit-group underscores, non-ASCII digits and anything outside the
//          i64 range are not integers here: the native side hands the handler an
//          i64, so a wider value can only be refused or wrapped, and wrapping is
//          a different row.
//   float  [+-]?([0-9]+(.[0-9]*)?|.[0-9]+)([eE][+-]?[0-9]+)? whose value is
//          finite. No `nan`, `inf`, hex floats or underscores, and a literal
//          that rounds to infinity (`1e999`) is refused rather than handed over
//          as inf. Every accepted text is one `float(text)` reads to the same
//          double.
//   bool   exactly `true`, `false`, `1` or `0`.
//   uuid   the 8-4-4-4-12 hex form, either case: RFC 4122 §3 makes UUID text
//          input case-insensitive, so `166B4751-...` names the same identifier
//          as `166b4751-...` and is not a 404. The value stays the text AS
//          SENT — the converter's value is a str, and handing back the text the
//          client wrote is what round-trips (`reverse()` and a redirect built
//          from the value name the same URL); PostgreSQL's uuid input and the
//          driver's uuid encoder both read either case.
//   slug   one or more of [A-Za-z0-9_-]. The value stays the text.
//   str    any non-empty segment; `path` is `str` spanning segments.
//
// The native server matches the raw request path and judges the PERCENT-DECODED
// segment (without `+`→space, which only a query string means), because that is
// the text an ASGI server hands the Python router: `/items/%31` is `/items/1`
// on every path.

const std = @import("std");

pub const Kind = enum(u8) {
    str,
    int,
    float,
    bool_val,
    uuid,
    slug,

    /// The converter a pattern names. `str` and `path` hand the text through
    /// unjudged; a name this file does not know is null, and the caller decides
    /// (the Python router's own converters stay Python's, everything else is
    /// text).
    pub fn fromName(name: []const u8) ?Kind {
        if (std.mem.eql(u8, name, "int")) return .int;
        if (std.mem.eql(u8, name, "float")) return .float;
        if (std.mem.eql(u8, name, "bool")) return .bool_val;
        if (std.mem.eql(u8, name, "uuid")) return .uuid;
        if (std.mem.eql(u8, name, "slug")) return .slug;
        if (std.mem.eql(u8, name, "str") or std.mem.eql(u8, name, "path")) return .str;
        return null;
    }
};

/// What a segment reads as under its converter. `text` slices the input.
pub const Parsed = union(enum) {
    int: i64,
    float: f64,
    boolean: bool,
    text: []const u8,
};

/// Read `text` (already percent-decoded) as `kind`; null when it is not one.
pub fn parse(kind: Kind, text: []const u8) ?Parsed {
    return switch (kind) {
        .str => .{ .text = text },
        .int => if (parseInt(text)) |n| .{ .int = n } else null,
        .float => if (parseFloat(text)) |f| .{ .float = f } else null,
        .bool_val => if (parseBool(text)) |b| .{ .boolean = b } else null,
        .uuid => if (isUuid(text)) .{ .text = text } else null,
        .slug => if (isSlug(text)) .{ .text = text } else null,
    };
}

pub fn parseInt(s: []const u8) ?i64 {
    var i: usize = 0;
    var negative = false;
    if (s.len > 0 and (s[0] == '+' or s[0] == '-')) {
        negative = s[0] == '-';
        i = 1;
    }
    if (i == s.len) return null;
    // The magnitude, bounded as it grows so a hostile run of digits is refused
    // at the first one past the range rather than wrapped.
    const limit: u64 = if (negative) @as(u64, 1) << 63 else (@as(u64, 1) << 63) - 1;
    var acc: u64 = 0;
    while (i < s.len) : (i += 1) {
        const d = s[i] -% '0';
        if (d > 9) return null;
        if (acc > (limit - d) / 10) return null;
        acc = acc * 10 + d;
    }
    if (negative) {
        if (acc == @as(u64, 1) << 63) return std.math.minInt(i64);
        // checked: acc is below 2^63 on this branch, so it is an i64 and so is its negation.
        return -@as(i64, @intCast(acc));
    }
    // checked: acc is at most 2^63 - 1 by the limit above.
    return @intCast(acc);
}

fn skipDigits(s: []const u8, start: usize) usize {
    var i = start;
    while (i < s.len and s[i] >= '0' and s[i] <= '9') i += 1;
    return i;
}

pub fn parseFloat(s: []const u8) ?f64 {
    var i: usize = 0;
    if (i < s.len and (s[i] == '+' or s[i] == '-')) i += 1;
    const int_start = i;
    i = skipDigits(s, i);
    var mantissa_digits = i - int_start;
    if (i < s.len and s[i] == '.') {
        const frac_start = i + 1;
        i = skipDigits(s, frac_start);
        mantissa_digits += i - frac_start;
    }
    if (mantissa_digits == 0) return null;
    if (i < s.len and (s[i] == 'e' or s[i] == 'E')) {
        i += 1;
        if (i < s.len and (s[i] == '+' or s[i] == '-')) i += 1;
        const exp_start = i;
        i = skipDigits(s, i);
        if (i == exp_start) return null;
    }
    if (i != s.len) return null;
    const f = std.fmt.parseFloat(f64, s) catch return null;
    if (!std.math.isFinite(f)) return null;
    return f;
}

pub fn parseBool(s: []const u8) ?bool {
    if (std.mem.eql(u8, s, "true") or std.mem.eql(u8, s, "1")) return true;
    if (std.mem.eql(u8, s, "false") or std.mem.eql(u8, s, "0")) return false;
    return null;
}

pub fn isUuid(s: []const u8) bool {
    if (s.len != 36) return false;
    for (s, 0..) |ch, i| {
        switch (i) {
            8, 13, 18, 23 => if (ch != '-') return false,
            else => switch (ch) {
                '0'...'9', 'a'...'f', 'A'...'F' => {},
                else => return false,
            },
        }
    }
    return true;
}

pub fn isSlug(s: []const u8) bool {
    if (s.len == 0) return false;
    for (s) |ch| switch (ch) {
        'a'...'z', 'A'...'Z', '0'...'9', '_', '-' => {},
        else => return false,
    };
    return true;
}

fn hexNibble(ch: u8) ?u8 {
    return switch (ch) {
        '0'...'9' => ch - '0',
        'a'...'f' => ch - 'a' + 10,
        'A'...'F' => ch - 'A' + 10,
        else => null,
    };
}

/// A percent-decoded segment: `text` is the input itself when it had no `%`,
/// otherwise decoded into `owned` (allocated from the caller's allocator, or
/// null when it fit the caller's scratch).
pub const Segment = struct {
    text: []const u8,
    owned: ?[]u8 = null,

    pub fn deinit(self: Segment, gpa: std.mem.Allocator) void {
        if (self.owned) |o| gpa.free(o);
    }
};

/// Percent-decode a path segment: `%XX` with two hex digits is that byte, any
/// other `%` is itself, and `+` stays `+` (a path uses it literally). Decoded
/// length never exceeds the raw length, so `scratch` holds it whenever it is at
/// least that long; otherwise the bytes come from `gpa`.
pub fn decodeSegment(raw: []const u8, scratch: []u8, gpa: std.mem.Allocator) error{OutOfMemory}!Segment {
    if (std.mem.findScalar(u8, raw, '%') == null) return .{ .text = raw };
    var owned: ?[]u8 = null;
    const out: []u8 = if (raw.len <= scratch.len) scratch[0..raw.len] else blk: {
        const buf = try gpa.alloc(u8, raw.len);
        owned = buf;
        break :blk buf;
    };
    var n: usize = 0;
    var i: usize = 0;
    while (i < raw.len) {
        if (raw[i] == '%' and i + 2 < raw.len) {
            if (hexNibble(raw[i + 1])) |hi| {
                if (hexNibble(raw[i + 2])) |lo| {
                    out[n] = (hi << 4) | lo;
                    n += 1;
                    i += 3;
                    continue;
                }
            }
        }
        out[n] = raw[i];
        n += 1;
        i += 1;
    }
    return .{ .text = out[0..n], .owned = owned };
}

/// Whether a request path, percent-decoded, is UTF-8 text. A path that is not
/// names no route: every dispatch path answers it with the unified 404 before
/// any lookup, rather than handing a handler the path with its invalid bytes
/// escaped (the native server's old reading) or replaced by U+FFFD (an ASGI
/// server's) — two readings of the same bytes. Python's twin is
/// `hyperdjango.paths.decode_path`.
pub fn decodedIsText(raw: []const u8, scratch: []u8, gpa: std.mem.Allocator) error{OutOfMemory}!bool {
    const seg = try decodeSegment(raw, scratch, gpa);
    defer seg.deinit(gpa);
    return std.unicode.utf8ValidateSlice(seg.text);
}

// ── tests ────────────────────────────────────────────────────────────────────

test "path_param decodedIsText: UTF-8 text, raw or percent-encoded; anything else refused" {
    var scratch: [8]u8 = undefined;
    for ([_][]const u8{ "/a/b", "/caf%C3%A9", "/caf\xc3\xa9", "/%", "/%zz", "/a+b" }) |ok| {
        try t.expect(try decodedIsText(ok, &scratch, t.allocator));
    }
    for ([_][]const u8{
        "/%FF", "/\xff", "/%C3", "/%ED%A0%80", "/%C0%AF", "/x/%80/%31%32%33%34%35%36%37%38",
    }) |bad| {
        try t.expect(!try decodedIsText(bad, &scratch, t.allocator));
    }
}

const t = std.testing;

test "path_param int: sign, leading zeros, i64 bounds, everything else refused" {
    try t.expectEqual(@as(?i64, 42), parseInt("42"));
    try t.expectEqual(@as(?i64, 7), parseInt("007"));
    try t.expectEqual(@as(?i64, -5), parseInt("-5"));
    try t.expectEqual(@as(?i64, 5), parseInt("+5"));
    try t.expectEqual(@as(?i64, 0), parseInt("-0"));
    try t.expectEqual(@as(?i64, std.math.maxInt(i64)), parseInt("9223372036854775807"));
    try t.expectEqual(@as(?i64, std.math.minInt(i64)), parseInt("-9223372036854775808"));
    try t.expectEqual(@as(?i64, 1), parseInt("0000000000000000000000000000000000001"));
    for ([_][]const u8{
        "",                    "+",                    "-",                    "abc",      "1.5",   " 5",
        "5 ",                  "1_000",                "0x10",                 "1e3",      "--5",   "+-5",
        "9223372036854775808", "-9223372036854775809", "99999999999999999999", "\u{0663}", "5\x00",
        "１",
    }) |bad| {
        try t.expectEqual(@as(?i64, null), parseInt(bad));
    }
}

test "path_param float: finite decimal and exponent forms only" {
    try t.expectEqual(@as(?f64, 1.5), parseFloat("1.5"));
    try t.expectEqual(@as(?f64, -0.25), parseFloat("-.25"));
    try t.expectEqual(@as(?f64, 3.0), parseFloat("3."));
    try t.expectEqual(@as(?f64, 1e10), parseFloat("1E10"));
    try t.expectEqual(@as(?f64, 2.5e-3), parseFloat("+2.5e-3"));
    try t.expectEqual(@as(?f64, 7.0), parseFloat("7"));
    try t.expectEqual(@as(?f64, 0.0), parseFloat("1e-999"));
    for ([_][]const u8{
        "",      ".",      "+",     "e5",  "1e", "1e+", "nan",   "NaN", "inf", "-inf", "infinity",
        "1e999", "-1e999", "0x1p3", "1_0", " 1", "1 ",  "1.5.2", "1,5", "abc",
    }) |bad| {
        try t.expectEqual(@as(?f64, null), parseFloat(bad));
    }
}

test "path_param bool: the four spellings, nothing else" {
    try t.expectEqual(@as(?bool, true), parseBool("true"));
    try t.expectEqual(@as(?bool, true), parseBool("1"));
    try t.expectEqual(@as(?bool, false), parseBool("false"));
    try t.expectEqual(@as(?bool, false), parseBool("0"));
    for ([_][]const u8{ "", "True", "FALSE", "yes", "no", "2", "on", "t", "01", " true" }) |bad| {
        try t.expectEqual(@as(?bool, null), parseBool(bad));
    }
}

test "path_param uuid and slug" {
    try t.expect(isUuid("166b4751-d702-4fb9-9a2a-cd6b69ed18d7"));
    try t.expect(isUuid("166B4751-D702-4FB9-9A2A-CD6B69ED18D7"));
    try t.expect(isUuid("166b4751-D702-4fb9-9A2A-cd6b69ed18d7"));
    try t.expect(!isUuid("166b4751-d702-4fb9-9a2a-cd6b69ed18dG"));
    try t.expect(!isUuid("166b4751_d702-4fb9-9a2a-cd6b69ed18d7"));
    try t.expect(!isUuid("166b4751d7024fb99a2acd6b69ed18d7"));
    try t.expect(!isUuid("166b4751-d702-4fb9-9a2a-cd6b69ed18d"));
    try t.expect(!isUuid("166b4751-d702-4fb9-9a2a-cd6b69ed18dg"));
    try t.expect(!isUuid("abcdefghijklmnop"));
    try t.expect(isSlug("hello-world_2"));
    try t.expect(!isSlug(""));
    try t.expect(!isSlug("a b"));
    try t.expect(!isSlug("caf\xc3\xa9"));
    try t.expect(!isSlug("a.b"));
}

test "path_param decodeSegment: %XX decoded, stray % and + literal, long input allocated" {
    var scratch: [8]u8 = undefined;
    const plain = try decodeSegment("abc", &scratch, t.allocator);
    try t.expectEqualStrings("abc", plain.text);
    const one = try decodeSegment("%31", &scratch, t.allocator);
    try t.expectEqualStrings("1", one.text);
    const tail = try decodeSegment("1%", &scratch, t.allocator);
    try t.expectEqualStrings("1%", tail.text);
    const bad = try decodeSegment("%zz+", &scratch, t.allocator);
    try t.expectEqualStrings("%zz+", bad.text);
    const long = try decodeSegment("%2B12345678901234", &scratch, t.allocator);
    defer long.deinit(t.allocator);
    try t.expect(long.owned != null);
    try t.expectEqualStrings("+12345678901234", long.text);
    try t.expectEqual(@as(?i64, 12345678901234), parseInt(long.text));
}
