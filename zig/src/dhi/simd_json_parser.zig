/// The SIMD scanning primitives `json_parser.zig` and `model_validator.zig`
/// build the platform's one JSON reader out of: whitespace skipping, zero-copy
/// string extraction, parallel digit parsing for integers and floats, and
/// escape processing.
///
/// This file used to carry a second, schema-aware parser beside those — its own
/// value reader, value skipper, object and array walkers and field-spec table,
/// four hundred lines reachable only from its own tests. Two JSON scanners in
/// one tree is one scanner too many: the dead half accepted documents the live
/// half refuses (it had no depth policy, no surrogate handling and a laxer
/// number grammar), so wiring it up later would have reintroduced disagreements
/// the live parser had already been fixed for. Only primitives live here now,
/// and the parser that uses them is `json_parser.zig`.
const std = @import("std");

/// Optimal SIMD block size - auto-detected at compile time.
/// Uses 64 bytes on AVX-512 capable CPUs, 32 bytes otherwise.
const optimal_block_size: usize = std.simd.suggestVectorLength(u8) orelse 32;

// ============================================================================
// SIMD Character Classification
// ============================================================================

/// JSON structural character classification result
pub const JsonCharMask = struct {
    quotes: u64, // "
    colons: u64, // :
    commas: u64, // ,
    open_braces: u64, // {
    close_braces: u64, // }
    open_brackets: u64, // [
    close_brackets: u64, // ]
    backslashes: u64, // \
};

/// SIMD classify 32 bytes of JSON to find structural characters.
/// Returns bitmasks for each character type.
pub fn classifyChunk32(data: *const [32]u8) JsonCharMask {
    const chunk: @Vector(32, u8) = data.*;

    const quote_char: @Vector(32, u8) = @splat('"');
    const colon_char: @Vector(32, u8) = @splat(':');
    const comma_char: @Vector(32, u8) = @splat(',');
    const open_brace: @Vector(32, u8) = @splat('{');
    const close_brace: @Vector(32, u8) = @splat('}');
    const open_bracket: @Vector(32, u8) = @splat('[');
    const close_bracket: @Vector(32, u8) = @splat(']');
    const backslash: @Vector(32, u8) = @splat('\\');

    return .{
        .quotes = @as(u32, @bitCast(chunk == quote_char)),
        .colons = @as(u32, @bitCast(chunk == colon_char)),
        .commas = @as(u32, @bitCast(chunk == comma_char)),
        .open_braces = @as(u32, @bitCast(chunk == open_brace)),
        .close_braces = @as(u32, @bitCast(chunk == close_brace)),
        .open_brackets = @as(u32, @bitCast(chunk == open_bracket)),
        .close_brackets = @as(u32, @bitCast(chunk == close_bracket)),
        .backslashes = @as(u32, @bitCast(chunk == backslash)),
    };
}

// ============================================================================
// SIMD Whitespace Skipping
// ============================================================================

/// Skip whitespace using SIMD.
/// Returns the index of the first non-whitespace character.
pub fn skipWhitespaceSIMD(json: []const u8, start: usize) usize {
    var i = start;

    // Process 16 bytes at a time
    const Block16 = @Vector(16, u8);
    const space: Block16 = @splat(' ');
    const tab: Block16 = @splat('\t');
    const newline: Block16 = @splat('\n');
    const cr: Block16 = @splat('\r');

    while (i + 16 <= json.len) {
        const chunk: Block16 = json[i..][0..16].*;
        const is_space = (chunk == space) | (chunk == tab) | (chunk == newline) | (chunk == cr);

        if (!@reduce(.And, is_space)) {
            // Found non-whitespace in this chunk
            const mask: u16 = @bitCast(is_space);
            const first_nonws = @ctz(~mask);
            return i + first_nonws;
        }
        i += 16;
    }

    // Scalar tail
    while (i < json.len) {
        const c = json[i];
        if (c != ' ' and c != '\t' and c != '\n' and c != '\r') {
            return i;
        }
        i += 1;
    }

    return i;
}

// ============================================================================
// Zero-Copy String Extraction
// ============================================================================

pub const StringResult = struct {
    slice: []const u8,
    end: usize,
    has_escapes: bool,
};

/// Extract a string value starting after the opening quote.
/// Uses SIMD to scan for closing quote, escape detection and the control
/// characters RFC 8259 §7 forbids unescaped. Returns the string slice (without
/// quotes), end position, and escape flag.
///
/// Three byte classes end a block's fast path — the quote that terminates the
/// string, the backslash that begins an escape, and any byte below 0x20, which
/// a conforming document always writes as an escape. The three comparisons are
/// OR-ed IN THE VECTOR DOMAIN and the lane mask is extracted once. That is what
/// makes the control class free: on a machine with no single-instruction
/// movemask the extraction is a short sequence, and the shape this replaces
/// paid for TWO of them per block and branched twice.
pub fn extractString(json: []const u8, start: usize) !StringResult {
    var i = start;
    var has_escapes = false;

    const Block32 = @Vector(32, u8);
    const quote_char: Block32 = @splat('"');
    const backslash_char: Block32 = @splat('\\');
    const first_printable: Block32 = @splat(0x20);

    while (i + 32 <= json.len) {
        const chunk: Block32 = json[i..][0..32].*;
        const ends_run = (chunk == quote_char) | (chunk == backslash_char) |
            (chunk < first_printable);
        const special: u32 = @bitCast(ends_run);

        if (special == 0) {
            i += 32;
            continue;
        }

        const at = i + @ctz(special);
        switch (json[at]) {
            '"' => return .{
                .slice = json[start..at],
                .end = at + 1,
                .has_escapes = has_escapes,
            },
            '\\' => {
                has_escapes = true;
                // The escaped character cannot terminate the string, whatever
                // it is; whether it names a valid escape is decided later, by
                // processEscapes, which is the only code that has to know.
                i = at + 2;
            },
            else => return error.ControlCharacterInString,
        }
    }

    // Scalar fallback for remaining bytes
    while (i < json.len) {
        const c = json[i];
        if (c == '"') {
            return .{
                .slice = json[start..i],
                .end = i + 1,
                .has_escapes = has_escapes,
            };
        }
        if (c == '\\') {
            has_escapes = true;
            i += 2; // Skip escape and next char
            if (i > json.len) return error.UnterminatedString;
            continue;
        }
        if (c < 0x20) return error.ControlCharacterInString;
        i += 1;
    }

    return error.UnterminatedString;
}

// ============================================================================
// SIMD Integer Parsing
// ============================================================================

pub const IntResult = struct {
    value: i64,
    end: usize,
};

/// Parse an integer using SIMD for fast digit processing.
/// Handles negative numbers.
pub fn parseInteger(json: []const u8, start: usize) !IntResult {
    var i = start;
    var negative = false;

    if (i >= json.len) return error.UnexpectedEndOfInput;

    // Check for negative sign
    if (json[i] == '-') {
        negative = true;
        i += 1;
        if (i >= json.len) return error.UnexpectedEndOfInput;
    }

    // Ensure first char is a digit
    if (json[i] < '0' or json[i] > '9') {
        return error.InvalidNumber;
    }

    // RFC 8259 §6: a zero stands alone, it never prefixes another digit, so
    // `0123` is not a number and a reader that takes it as 123 disagrees with
    // every reader that refuses it. The first digit is already loaded, so the
    // whole rule is one comparison against a byte in a register.
    if (json[i] == '0' and i + 1 < json.len and json[i + 1] >= '0' and json[i + 1] <= '9') {
        return error.LeadingZeroInNumber;
    }

    var value: i64 = 0;

    // Fast path: process 8 digits at once using SIMD
    while (i + 8 <= json.len) {
        // checked: the loop condition on the line above is i + 8 <= json.len, so the eight
        // bytes are present.
        const chunk: [8]u8 = json[i..][0..8].*;
        const digits: @Vector(8, u8) = chunk;
        const zeros: @Vector(8, u8) = @splat('0');
        const nines: @Vector(8, u8) = @splat('9');

        // Check if all 8 bytes are digits
        const ge_zero = digits >= zeros;
        const le_nine = digits <= nines;
        const all_digits = @reduce(.And, ge_zero) and @reduce(.And, le_nine);

        if (!all_digits) break;

        // Convert 8 digits to value
        const values = digits - zeros;
        const expanded: @Vector(8, u64) = values;
        const multipliers: @Vector(8, u64) = .{ 10_000_000, 1_000_000, 100_000, 10_000, 1_000, 100, 10, 1 };
        const products = expanded * multipliers;
        const sum = @reduce(.Add, products);

        // Check for overflow
        // checked: sum is the weighted total of eight decimal digits, at most 99999999, so it
        // converts exactly.
        if (value > @divTrunc(std.math.maxInt(i64) - @as(i64, @intCast(sum)), 100_000_000)) {
            return error.IntegerOverflow;
        }

        // checked: the same eight-digit sum, and the line above refuses the multiplication that
        // would overflow before it happens.
        value = value * 100_000_000 + @as(i64, @intCast(sum));
        i += 8;
    }

    // Handle remaining digits
    while (i < json.len and json[i] >= '0' and json[i] <= '9') {
        const digit: i64 = json[i] - '0';
        // Check for overflow
        if (value > @divTrunc(std.math.maxInt(i64) - digit, 10)) {
            return error.IntegerOverflow;
        }
        value = value * 10 + digit;
        i += 1;
    }

    return .{
        .value = if (negative) -value else value,
        .end = i,
    };
}

// ============================================================================
// Float Parsing
// ============================================================================

pub const FloatResult = struct {
    value: f64,
    end: usize,
};

/// Parse a floating point number.
/// Uses std.fmt.parseFloat for correctness, but with optimized bounds detection.
pub fn parseFloat(json: []const u8, start: usize) !FloatResult {
    var i = start;

    // Find end of number
    if (i >= json.len) return error.UnexpectedEndOfInput;

    const num_start = i;

    // Skip optional negative sign
    if (json[i] == '-') i += 1;

    // Integer part: at least one digit, and a leading zero stands alone
    // (RFC 8259 §6). Zig's float parser is happy with shapes JSON is not —
    // `01.5`, `1.`, `1e` — so each one is refused here rather than silently
    // given a value no other reader of the same bytes would produce.
    if (i >= json.len or json[i] < '0' or json[i] > '9') return error.InvalidNumber;
    if (json[i] == '0' and i + 1 < json.len and json[i + 1] >= '0' and json[i + 1] <= '9') {
        return error.LeadingZeroInNumber;
    }
    while (i < json.len and json[i] >= '0' and json[i] <= '9') {
        i += 1;
    }

    // Optional fraction: the point must be followed by at least one digit.
    if (i < json.len and json[i] == '.') {
        i += 1;
        const fraction_start = i;
        while (i < json.len and json[i] >= '0' and json[i] <= '9') {
            i += 1;
        }
        if (i == fraction_start) return error.InvalidNumber;
    }

    // Optional exponent: the marker and its sign must be followed by digits.
    if (i < json.len and (json[i] == 'e' or json[i] == 'E')) {
        i += 1;
        if (i < json.len and (json[i] == '+' or json[i] == '-')) {
            i += 1;
        }
        const exponent_start = i;
        while (i < json.len and json[i] >= '0' and json[i] <= '9') {
            i += 1;
        }
        if (i == exponent_start) return error.InvalidNumber;
    }

    const num_str = json[num_start..i];
    const value = std.fmt.parseFloat(f64, num_str) catch return error.InvalidNumber;

    return .{
        .value = value,
        .end = i,
    };
}

// ============================================================================
// String Escape Processing
// ============================================================================

/// Why a string's escape sequence was refused, and where.
pub const EscapeFailure = struct {
    /// Byte offset WITHIN the string's contents of the backslash that was refused.
    offset: usize,
    /// What a document this parser accepts would have had there.
    expected: []const u8,
};

/// A decoded string, and whether it needs the lenient decoder.
pub const EscapeText = struct {
    text: []u8,
    /// True when `text` carries a surrogate code point in its three-byte form.
    /// That is not valid UTF-8, so the caller decodes with `surrogatepass`;
    /// see the unpaired-surrogate note in processEscapes.
    has_lone_surrogate: bool,
};

pub const EscapeOutcome = union(enum) {
    ok: EscapeText,
    invalid: EscapeFailure,
};

/// Read four hexadecimal digits, strictly. std.fmt.parseInt is not the right
/// tool here: it also accepts a sign and `_` digit separators, so `\u+12_3`
/// would decode to a code point no other JSON reader produces.
fn parseHex4(digits: *const [4]u8) ?u21 {
    var value: u21 = 0;
    for (digits) |digit| {
        const nibble: u21 = switch (digit) {
            '0'...'9' => digit - '0',
            'a'...'f' => digit - 'a' + 10,
            'A'...'F' => digit - 'A' + 10,
            else => return null,
        };
        value = value * 16 + nibble;
    }
    return value;
}

/// Decode the escape sequences in a JSON string's contents.
///
/// RFC 8259 §7 defines exactly nine escapes. Anything else — `\x41`, `\a`, a
/// `\u` with fewer than four hexadecimal digits or with a non-hex digit — is
/// refused rather than copied through verbatim, because a reader that keeps the
/// backslash and a reader that refuses the document disagree about what the
/// client sent, and the bytes after the backslash are the client's to choose.
///
/// An unpaired surrogate is the one malformed-looking shape that is NOT
/// refused: `json.loads` keeps `\ud800` as that code point, so this keeps it
/// too, written in the three-byte form a `surrogatepass` decode reads back.
/// Dropping it — which is what encoding it strictly and skipping the failure
/// did — makes `admin\ud800` and `admin` one value here and two everywhere
/// else.
pub fn processEscapes(input: []const u8, allocator: std.mem.Allocator) error{OutOfMemory}!EscapeOutcome {
    // Decoding never grows a string: every escape is at least two bytes in and
    // at most four bytes out, and an ordinary byte is one for one. So the input
    // length is an exact upper bound, one allocation serves the whole decode,
    // and every append below can skip its capacity check.
    var result: std.ArrayList(u8) = try .initCapacity(allocator, input.len);
    errdefer result.deinit(allocator);
    var has_lone_surrogate = false;

    const failure: ?EscapeFailure = blk: {
        var i: usize = 0;
        while (i < input.len) {
            if (input[i] != '\\') {
                result.appendAssumeCapacity(input[i]);
                i += 1;
                continue;
            }
            const escape_at = i;
            if (i + 1 >= input.len) {
                break :blk .{ .offset = escape_at, .expected = "an escape sequence after the backslash" };
            }
            switch (input[i + 1]) {
                '"' => {
                    result.appendAssumeCapacity('"');
                    i += 2;
                },
                '\\' => {
                    result.appendAssumeCapacity('\\');
                    i += 2;
                },
                '/' => {
                    result.appendAssumeCapacity('/');
                    i += 2;
                },
                'b' => {
                    result.appendAssumeCapacity(0x08);
                    i += 2;
                },
                'f' => {
                    result.appendAssumeCapacity(0x0C);
                    i += 2;
                },
                'n' => {
                    result.appendAssumeCapacity('\n');
                    i += 2;
                },
                'r' => {
                    result.appendAssumeCapacity('\r');
                    i += 2;
                },
                't' => {
                    result.appendAssumeCapacity('\t');
                    i += 2;
                },
                'u' => {
                    if (i + 6 > input.len) {
                        break :blk .{ .offset = escape_at, .expected = "four hexadecimal digits after \\u" };
                    }
                    var codepoint: u21 = parseHex4(input[i + 2 ..][0..4]) orelse {
                        break :blk .{ .offset = escape_at, .expected = "four hexadecimal digits after \\u" };
                    };
                    i += 6;

                    // RFC 8259: surrogate pairs \uD800-\uDBFF + \uDC00-\uDFFF
                    if (codepoint >= 0xD800 and codepoint <= 0xDBFF and
                        i + 6 <= input.len and input[i] == '\\' and input[i + 1] == 'u')
                    {
                        if (parseHex4(input[i + 2 ..][0..4])) |low| {
                            if (low >= 0xDC00 and low <= 0xDFFF) {
                                // Combine: (high - 0xD800) * 0x400 + (low - 0xDC00) + 0x10000
                                codepoint = @as(u21, @intCast(
                                    (@as(u32, codepoint) - 0xD800) * 0x400 +
                                        (@as(u32, low) - 0xDC00) + 0x10000,
                                ));
                                i += 6; // consume the \uXXXX low surrogate
                            }
                        }
                    }

                    if (codepoint >= 0xD800 and codepoint <= 0xDFFF) {
                        // Unpaired: keep the code point, in the encoding a
                        // surrogatepass decode reads back as itself.
                        // checked: the enclosing test pins codepoint to 0xD800..0xDFFF, so
                        // `codepoint >> 12` is exactly 13 and 0xE0 | 13 is 0xED, a byte.
                        result.appendAssumeCapacity(@intCast(0xE0 | (codepoint >> 12)));
                        // checked: six bits (& 0x3F, at most 63) under 0x80 is at most 0xBF.
                        result.appendAssumeCapacity(@intCast(0x80 | ((codepoint >> 6) & 0x3F)));
                        // checked: six bits (& 0x3F, at most 63) under 0x80 is at most 0xBF.
                        result.appendAssumeCapacity(@intCast(0x80 | (codepoint & 0x3F)));
                        has_lone_surrogate = true;
                    } else {
                        // bounded: four bytes is the widest UTF-8 encoding of any code point,
                        // and utf8Encode refuses rather than writing past the slice it is given
                        // — the catch on the next lines answers with a refusal.
                        var buf: [4]u8 = undefined;
                        // Every non-surrogate value four hex digits can name, and every
                        // value a combined pair can name, is encodable; a refusal here
                        // rather than `unreachable` keeps a future change honest.
                        const len = std.unicode.utf8Encode(codepoint, &buf) catch {
                            break :blk .{ .offset = escape_at, .expected = "a Unicode code point in the \\u escape" };
                        };
                        result.appendSliceAssumeCapacity(buf[0..len]);
                    }
                },
                else => {
                    break :blk .{ .offset = escape_at, .expected = "one of \" \\ / b f n r t u after the backslash" };
                },
            }
        }
        break :blk null;
    };

    if (failure) |refused| {
        result.deinit(allocator);
        return .{ .invalid = refused };
    }
    return .{ .ok = .{
        .text = try result.toOwnedSlice(allocator),
        .has_lone_surrogate = has_lone_surrogate,
    } };
}

// ============================================================================
// Tests
// ============================================================================

test "skipWhitespaceSIMD" {
    try std.testing.expectEqual(@as(usize, 3), skipWhitespaceSIMD("   hello", 0));
    try std.testing.expectEqual(@as(usize, 0), skipWhitespaceSIMD("hello", 0));
    try std.testing.expectEqual(@as(usize, 5), skipWhitespaceSIMD("\t\n\r  x", 0));
}

test "extractString" {
    const result1 = try extractString("hello\"", 0);
    try std.testing.expectEqualStrings("hello", result1.slice);
    try std.testing.expect(!result1.has_escapes);

    const result2 = try extractString("hello\\nworld\"", 0);
    try std.testing.expectEqualStrings("hello\\nworld", result2.slice);
    try std.testing.expect(result2.has_escapes);
}

test "parseInteger" {
    const result1 = try parseInteger("12345", 0);
    try std.testing.expectEqual(@as(i64, 12345), result1.value);

    const result2 = try parseInteger("-9876", 0);
    try std.testing.expectEqual(@as(i64, -9876), result2.value);

    const result3 = try parseInteger("12345678901234", 0);
    try std.testing.expectEqual(@as(i64, 12345678901234), result3.value);
}

test "parseFloat" {
    const result1 = try parseFloat("3.14159", 0);
    try std.testing.expectApproxEqRel(@as(f64, 3.14159), result1.value, 1e-10);

    const result2 = try parseFloat("-2.5e10", 0);
    try std.testing.expectApproxEqRel(@as(f64, -2.5e10), result2.value, 1e-10);
}

fn expectEscaped(expected: []const u8, input: []const u8) !void {
    const outcome = try processEscapes(input, std.testing.allocator);
    switch (outcome) {
        .ok => |decoded| {
            defer std.testing.allocator.free(decoded.text);
            try std.testing.expectEqualStrings(expected, decoded.text);
        },
        .invalid => return error.TestUnexpectedResult,
    }
}

fn expectEscapeRefused(input: []const u8) !void {
    const outcome = try processEscapes(input, std.testing.allocator);
    switch (outcome) {
        .ok => |decoded| {
            std.testing.allocator.free(decoded.text);
            return error.TestUnexpectedResult;
        },
        .invalid => {},
    }
}

test "processEscapes" {
    try expectEscaped("hello\nworld", "hello\\nworld");
    try expectEscaped("tab\there", "tab\\there");
    try expectEscaped("quote\"here", "quote\\\"here");
    try expectEscaped("\u{2764}", "\\u2764");
    try expectEscaped("\u{1f389}", "\\ud83c\\udf89");
}

test "processEscapes: a malformed escape is refused, never copied through" {
    try expectEscapeRefused("\\x41");
    try expectEscapeRefused("\\a");
    try expectEscapeRefused("\\u123");
    try expectEscapeRefused("\\u12");
    try expectEscapeRefused("\\u");
    try expectEscapeRefused("\\uZZZZ");
    try expectEscapeRefused("\\u+123");
    try expectEscapeRefused("\\u1_23");
    try expectEscapeRefused("abc\\");
}

test "processEscapes: an unpaired surrogate is kept, not dropped" {
    // WTF-8 for U+D800, which a surrogatepass decode reads back as the code
    // point itself. The old shape produced "" for this input and "ab" for the
    // next, which is a different string than every other reader sees.
    const outcome = try processEscapes("\\ud800", std.testing.allocator);
    switch (outcome) {
        .ok => |decoded| {
            defer std.testing.allocator.free(decoded.text);
            try std.testing.expect(decoded.has_lone_surrogate);
            try std.testing.expectEqualSlices(u8, &[_]u8{ 0xED, 0xA0, 0x80 }, decoded.text);
        },
        .invalid => return error.TestUnexpectedResult,
    }

    const around = try processEscapes("a\\ud800b", std.testing.allocator);
    switch (around) {
        .ok => |decoded| {
            defer std.testing.allocator.free(decoded.text);
            try std.testing.expect(decoded.has_lone_surrogate);
            try std.testing.expectEqualSlices(u8, &[_]u8{ 'a', 0xED, 0xA0, 0x80, 'b' }, decoded.text);
        },
        .invalid => return error.TestUnexpectedResult,
    }
}

test "extractString: a raw control character inside a string is refused" {
    try std.testing.expectError(error.ControlCharacterInString, extractString("a\x01b\"", 0));
    try std.testing.expectError(error.ControlCharacterInString, extractString("a\tb\"", 0));
    // Past the 32-byte SIMD block, so the vector class is exercised too.
    try std.testing.expectError(
        error.ControlCharacterInString,
        extractString("aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\x1fbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\"", 0),
    );
    // DEL is not a control character for this rule and stays accepted.
    const ok_del = try extractString("a\x7fb\"", 0);
    try std.testing.expectEqualStrings("a\x7fb", ok_del.slice);
}

test "number scanners: leading zeros and truncated numbers are refused" {
    try std.testing.expectError(error.LeadingZeroInNumber, parseInteger("0123", 0));
    try std.testing.expectError(error.LeadingZeroInNumber, parseInteger("-0123", 0));
    try std.testing.expectError(error.LeadingZeroInNumber, parseFloat("01.5", 0));
    try std.testing.expectError(error.InvalidNumber, parseFloat("1.", 0));
    try std.testing.expectError(error.InvalidNumber, parseFloat("1e", 0));
    try std.testing.expectError(error.InvalidNumber, parseFloat("1e+", 0));
    try std.testing.expectEqual(@as(i64, 0), (try parseInteger("0", 0)).value);
    try std.testing.expectEqual(@as(i64, 0), (try parseInteger("-0", 0)).value);
    try std.testing.expectApproxEqRel(@as(f64, 0.5), (try parseFloat("0.5", 0)).value, 1e-12);
}
