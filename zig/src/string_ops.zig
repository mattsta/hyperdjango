// string_ops.zig — SIMD-accelerated string operations for Python.
//
// html_escape: 16-byte SIMD scan for <, >, &, ", '
// url_encode: 16-byte SIMD scan for unreserved chars (passthrough) vs encode
// url_decode: percent-decode with hex digit SIMD
// parse_query_string: SIMD & and = delimiter scan
// xor_bytes: 32-byte SIMD XOR with cyclically repeating mask

const std = @import("std");
const repeat = @import("repeat").repeat;
const py = @import("py.zig");
const c = py.c;

const allocator = std.heap.c_allocator;

// ── html_escape ──────────────────────────────────────────────────────────────

// bounded: the five HTML metacharacters, written out in full at compile time.
const html_replacements = [5]struct { char: u8, repl: []const u8 }{
    .{ .char = '&', .repl = "&amp;" },
    .{ .char = '<', .repl = "&lt;" },
    .{ .char = '>', .repl = "&gt;" },
    .{ .char = '"', .repl = "&quot;" },
    .{ .char = '\'', .repl = "&#x27;" },
};

pub fn html_escape(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var str_ptr: [*c]const u8 = null;
    var str_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#", &str_ptr, &str_len) == 0) return null;

    if (str_len <= 0) return py.newString("");

    // checked: str_ptr and str_len came together out of one PyArg_ParseTuple "s#" conversion,
    // which fails the call rather than returning a pointer that does not cover its length, and
    // the branch above returns for a non-positive length.
    const input: []const u8 = str_ptr[0..@intCast(str_len)];

    // Worst case: every char becomes &#x27; (6 bytes)
    const buf = allocator.alloc(u8, input.len * 6) catch return null;
    defer allocator.free(buf);
    var out: usize = 0;

    const Block16 = @Vector(16, u8);
    const amp: Block16 = @splat('&');
    const lt: Block16 = @splat('<');
    const gt: Block16 = @splat('>');
    const quot: Block16 = @splat('"');
    const apos: Block16 = @splat('\'');

    var i: usize = 0;

    // SIMD: 16 bytes at a time
    while (i + 16 <= input.len) {
        const chunk: Block16 = input[i..][0..16].*;
        const need_escape = (chunk == amp) | (chunk == lt) | (chunk == gt) | (chunk == quot) | (chunk == apos);
        if (!@reduce(.Or, need_escape)) {
            // No special chars — bulk copy
            @memcpy(buf[out..][0..16], input[i..][0..16]);
            out += 16;
            i += 16;
        } else {
            // Has special chars — scalar this chunk
            for (input[i..][0..16]) |ch| {
                switch (ch) {
                    '&' => {
                        @memcpy(buf[out..][0..5], "&amp;");
                        out += 5;
                    },
                    '<' => {
                        @memcpy(buf[out..][0..4], "&lt;");
                        out += 4;
                    },
                    '>' => {
                        @memcpy(buf[out..][0..4], "&gt;");
                        out += 4;
                    },
                    '"' => {
                        @memcpy(buf[out..][0..6], "&quot;");
                        out += 6;
                    },
                    '\'' => {
                        @memcpy(buf[out..][0..6], "&#x27;");
                        out += 6;
                    },
                    else => {
                        buf[out] = ch;
                        out += 1;
                    },
                }
            }
            i += 16;
        }
    }

    // Scalar tail
    while (i < input.len) {
        const ch = input[i];
        switch (ch) {
            '&' => {
                @memcpy(buf[out..][0..5], "&amp;");
                out += 5;
            },
            '<' => {
                @memcpy(buf[out..][0..4], "&lt;");
                out += 4;
            },
            '>' => {
                @memcpy(buf[out..][0..4], "&gt;");
                out += 4;
            },
            '"' => {
                @memcpy(buf[out..][0..6], "&quot;");
                out += 6;
            },
            '\'' => {
                @memcpy(buf[out..][0..6], "&#x27;");
                out += 6;
            },
            else => {
                buf[out] = ch;
                out += 1;
            },
        }
        i += 1;
    }

    return py.newString(buf[0..out]);
}

// ── url_encode ───────────────────────────────────────────────────────────────

fn isUnreserved(ch: u8) bool {
    return (ch >= 'A' and ch <= 'Z') or (ch >= 'a' and ch <= 'z') or
        (ch >= '0' and ch <= '9') or ch == '-' or ch == '_' or ch == '.' or ch == '~';
}

const hex_digits = "0123456789ABCDEF";

pub fn url_encode(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var str_ptr: [*c]const u8 = null;
    var str_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#", &str_ptr, &str_len) == 0) return null;

    if (str_len <= 0) return py.newString("");

    // checked: str_ptr and str_len came together out of one PyArg_ParseTuple "s#" conversion,
    // which fails the call rather than returning a pointer that does not cover its length, and
    // the branch above returns for a non-positive length.
    const input: []const u8 = str_ptr[0..@intCast(str_len)];

    // Worst case: every byte becomes %XX (3x)
    const buf = allocator.alloc(u8, input.len * 3) catch return null;
    defer allocator.free(buf);
    var out: usize = 0;

    const Block16 = @Vector(16, u8);

    var i: usize = 0;

    // SIMD fast path: check 16 bytes at a time for all-unreserved
    while (i + 16 <= input.len) {
        const chunk: Block16 = input[i..][0..16].*;

        // Check if all chars are unreserved (alphanumeric or -_.~)
        const ge_A = chunk >= @as(Block16, @splat('A'));
        const le_Z = chunk <= @as(Block16, @splat('Z'));
        const ge_a = chunk >= @as(Block16, @splat('a'));
        const le_z = chunk <= @as(Block16, @splat('z'));
        const ge_0 = chunk >= @as(Block16, @splat('0'));
        const le_9 = chunk <= @as(Block16, @splat('9'));
        const is_dash = chunk == @as(Block16, @splat('-'));
        const is_under = chunk == @as(Block16, @splat('_'));
        const is_dot = chunk == @as(Block16, @splat('.'));
        const is_tilde = chunk == @as(Block16, @splat('~'));

        const is_upper = ge_A & le_Z;
        const is_lower = ge_a & le_z;
        const is_digit = ge_0 & le_9;
        const is_unreserved = is_upper | is_lower | is_digit | is_dash | is_under | is_dot | is_tilde;

        if (@reduce(.And, is_unreserved)) {
            // All unreserved — bulk copy
            @memcpy(buf[out..][0..16], input[i..][0..16]);
            out += 16;
            i += 16;
        } else {
            // Has reserved chars — scalar this chunk
            for (input[i..][0..16]) |ch| {
                if (isUnreserved(ch)) {
                    buf[out] = ch;
                    out += 1;
                } else {
                    buf[out] = '%';
                    buf[out + 1] = hex_digits[ch >> 4];
                    buf[out + 2] = hex_digits[ch & 0x0F];
                    out += 3;
                }
            }
            i += 16;
        }
    }

    // Scalar tail
    while (i < input.len) {
        const ch = input[i];
        if (isUnreserved(ch)) {
            buf[out] = ch;
            out += 1;
        } else {
            buf[out] = '%';
            buf[out + 1] = hex_digits[ch >> 4];
            buf[out + 2] = hex_digits[ch & 0x0F];
            out += 3;
        }
        i += 1;
    }

    return py.newString(buf[0..out]);
}

// ── url_decode ───────────────────────────────────────────────────────────────

fn hexVal(ch: u8) ?u8 {
    if (ch >= '0' and ch <= '9') return ch - '0';
    if (ch >= 'A' and ch <= 'F') return ch - 'A' + 10;
    if (ch >= 'a' and ch <= 'f') return ch - 'a' + 10;
    return null;
}

/// Percent-decode `input` into `buf` (at least `input.len` bytes) and return
/// the decoded length. A `%` not followed by two hex digits is kept as itself;
/// `+` is kept as itself (that is form decoding, which `decodeInPlace` does).
fn percentDecode(input: []const u8, buf: []u8) usize {
    var out: usize = 0;
    var i: usize = 0;

    // SIMD fast path: scan 16 bytes for %
    const Block16 = @Vector(16, u8);
    const pct: Block16 = @splat('%');

    while (i + 16 <= input.len) {
        const chunk: Block16 = input[i..][0..16].*;
        const has_pct = @reduce(.Or, chunk == pct);

        if (!has_pct) {
            // No % — bulk copy
            @memcpy(buf[out..][0..16], input[i..][0..16]);
            out += 16;
            i += 16;
        } else {
            // Has encoded chars — go scalar for this section
            break;
        }
    }

    // Scalar for remainder (or from where SIMD stopped)
    while (i < input.len) {
        if (input[i] == '%' and i + 2 < input.len) {
            const hi = hexVal(input[i + 1]);
            const lo = hexVal(input[i + 2]);
            if (hi != null and lo != null) {
                buf[out] = (hi.? << 4) | lo.?;
                out += 1;
                i += 3;
                continue;
            }
        }
        buf[out] = input[i];
        out += 1;
        i += 1;
    }
    return out;
}

/// Build a `str` from percent-decoded bytes, refusing bytes that are not UTF-8.
///
/// There is no second reading. A Latin-1 fallback made `%FF` and `%C3%BF`
/// both come back as "ÿ" — two different byte strings, one answer, and no way
/// for the caller to tell which decoding was applied. The refusal is CPython's
/// own UnicodeDecodeError (so the offset is the codec's, counted in the
/// decoded bytes) with `what` — which field was refused — put in front of the
/// codec's reason. Callers that need the octets use `url_decode_bytes`.
pub fn newStrUtf8Strict(bytes: []const u8, what: [:0]const u8) ?*c.PyObject {
    if (py.newString(bytes)) |s| return s;
    if (c.PyErr_ExceptionMatches(c.PyExc_UnicodeDecodeError) == 0) return null;
    const exc = c.PyErr_GetRaisedException() orelse return null;
    // "<what>: <codec reason>", built as a Python str so no fixed buffer holds it.
    // Should any step fail, the field name alone is still the reason.
    var named: ?*c.PyObject = null;
    if (c.PyUnicodeDecodeError_GetReason(exc)) |r| {
        named = c.PyUnicode_FromFormat("%s: %U", what.ptr, r);
        c.Py_DecRef(r);
    }
    const named_utf8: ?[*:0]const u8 = if (named) |n| c.PyUnicode_AsUTF8(n) else null;
    c.PyErr_Clear();
    _ = c.PyUnicodeDecodeError_SetReason(exc, named_utf8 orelse what.ptr);
    if (named) |n| c.Py_DecRef(n);
    c.PyErr_Clear();
    c.PyErr_SetRaisedException(exc);
    return null;
}

/// url_decode(text) -> str
///
/// Percent-decodes and returns the result as text. Decoded bytes that are not
/// UTF-8 raise UnicodeDecodeError (a ValueError) naming the offset; there is
/// no Latin-1 reading. `url_decode_bytes` returns the octets themselves.
pub fn url_decode(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var str_ptr: [*c]const u8 = null;
    var str_len: c.Py_ssize_t = 0;
    // "s#" is fine here because input is percent-encoded ASCII
    if (c.PyArg_ParseTuple(args, "s#", &str_ptr, &str_len) == 0) return null;

    if (str_len <= 0) return py.newString("");

    // checked: str_ptr and str_len came together out of one PyArg_ParseTuple "s#" conversion,
    // which fails the call rather than returning a pointer that does not cover its length, and
    // the branch above returns for a non-positive length.
    const input: []const u8 = str_ptr[0..@intCast(str_len)];

    // Fast path: if no % at all, return input directly (zero-copy)
    if (std.mem.findScalar(u8, input, '%') == null) {
        return py.newString(input);
    }

    const buf = allocator.alloc(u8, input.len) catch return c.PyErr_NoMemory();
    defer allocator.free(buf);
    const out = percentDecode(input, buf);
    return newStrUtf8Strict(buf[0..out], "percent-decoded text");
}

/// url_decode_bytes(text) -> bytes
///
/// Percent-decodes and returns the octets, whatever they are. Every byte
/// string survives `url_encode` → `url_decode_bytes`, including the ones that
/// are not UTF-8 and that `url_decode` therefore refuses.
pub fn url_decode_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var str_ptr: [*c]const u8 = null;
    var str_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#", &str_ptr, &str_len) == 0) return null;

    if (str_len <= 0) return py.newBytes("");

    // checked: str_ptr and str_len came together out of one PyArg_ParseTuple "s#" conversion,
    // which fails the call rather than returning a pointer that does not cover its length, and
    // the branch above returns for a non-positive length.
    const input: []const u8 = str_ptr[0..@intCast(str_len)];

    if (std.mem.findScalar(u8, input, '%') == null) {
        return py.newBytes(input);
    }

    const buf = allocator.alloc(u8, input.len) catch return c.PyErr_NoMemory();
    defer allocator.free(buf);
    const out = percentDecode(input, buf);
    return py.newBytes(buf[0..out]);
}

// ── parse_query_string ───────────────────────────────────────────────────────

/// parse_query_string(qs, max_fields=0) → dict[str, list[str]]
///
/// `max_fields` bounds how many pairs this will build. It is an argument
/// rather than a global because one caller must NOT apply it: the debug 500
/// page renders the query string it was given, and a cap raising from inside
/// the error renderer would replace the report. Everything on the request path
/// passes the setting, and a body past it stops here rather than being fully
/// built and counted afterwards — each pair costs a str key, a str value and a
/// one-element list, so counting after the fact is the work the limit exists
/// to prevent.
pub fn parse_query_string(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // Accept any string — ASGI passes query_string as bytes decoded via latin-1,
    // which can contain byte values 0x80-0xFF that aren't valid UTF-8.
    // Use "O" and try UTF-8 first, fall back to latin-1 encoding.
    var obj: ?*c.PyObject = null;
    var max_fields: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "O|n", &obj, &max_fields) == 0) return null;
    const cap: usize = if (max_fields > 0) @intCast(max_fields) else 0;
    var field_count: usize = 0;

    var str_ptr: [*c]const u8 = null;
    var str_len: c.Py_ssize_t = 0;
    var latin1_encoded: ?*c.PyObject = null;

    // Bytes are the query's own octets — what a request's query string IS on
    // the wire — and are parsed as they are. A str is text: its UTF-8 form is
    // parsed, and only a str that has none falls back to its Latin-1 image.
    if (c.PyBytes_Check(obj) != 0) {
        var raw_ptr: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(obj, @ptrCast(&raw_ptr), &str_len) < 0) return null;
        str_ptr = raw_ptr;
    } else str_ptr = c.PyUnicode_AsUTF8AndSize(obj, &str_len);
    if (str_ptr == null) {
        // Non-UTF-8 — encode to latin-1 bytes (lossless for codepoints 0-255)
        c.PyErr_Clear();
        latin1_encoded = c.PyUnicode_AsLatin1String(obj) orelse return null;
        var enc_len: c.Py_ssize_t = 0;
        var enc_ptr: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(latin1_encoded.?, @ptrCast(&enc_ptr), &enc_len) < 0) {
            c.Py_DecRef(latin1_encoded.?);
            return null;
        }
        str_ptr = enc_ptr;
        str_len = enc_len;
    }
    defer if (latin1_encoded) |e| c.Py_DecRef(e);

    const dict = py.newDict() orelse return null;

    if (str_len <= 0) return dict;

    // checked: str_ptr and str_len came together out of one PyArg_ParseTuple "s#" conversion,
    // which fails the call rather than returning a pointer that does not cover its length, and
    // the branch above returns for a non-positive length.
    const input: []const u8 = str_ptr[0..@intCast(str_len)];

    // Split on & then split each part on =
    var pair_it = std.mem.splitScalar(u8, input, '&');
    while (pair_it.next()) |pair| {
        if (pair.len == 0) continue;

        if (cap != 0 and field_count == cap) {
            c.Py_DecRef(dict);
            py.setValueError("Too many fields. Maximum is {d}.", .{cap});
            return null;
        }
        field_count += 1;

        var key: []const u8 = undefined;
        var value: []const u8 = "";

        if (std.mem.findScalar(u8, pair, '=')) |eq_pos| {
            key = pair[0..eq_pos];
            value = pair[eq_pos + 1 ..];
        } else {
            key = pair;
        }

        // URL-decode key and value
        // Out of memory is an error, never a pair silently left out.
        const decoded_key = decodeInPlace(key) catch {
            c.Py_DecRef(dict);
            _ = c.PyErr_NoMemory();
            return null;
        };
        defer allocator.free(decoded_key);
        const decoded_val = decodeInPlace(value) catch {
            c.Py_DecRef(dict);
            _ = c.PyErr_NoMemory();
            return null;
        };
        defer allocator.free(decoded_val);

        // A key or value whose decoded bytes are not UTF-8 is refused, naming
        // which of the two it was; there is no Latin-1 reading.
        const py_key = newStrUtf8Strict(decoded_key, "query-string key") orelse {
            c.Py_DecRef(dict);
            return null;
        };
        const py_val = newStrUtf8Strict(decoded_val, "query-string value") orelse {
            c.Py_DecRef(py_key);
            c.Py_DecRef(dict);
            return null;
        };

        // Get or create list for this key
        // local: `dict` is the result this call is building (py.newDict above); it is
        // returned only after the parse, and the list is appended to at once.
        const existing = c.PyDict_GetItem(dict, py_key);
        if (existing) |list| {
            _ = c.PyList_Append(list, py_val);
        } else {
            const list = c.PyList_New(1) orelse {
                c.Py_DecRef(py_key);
                c.Py_DecRef(py_val);
                c.Py_DecRef(dict);
                return null;
            };
            // PyList_SET_ITEM steals the reference
            _ = c.PyList_SetItem(list, 0, py_val);
            _ = c.PyDict_SetItem(dict, py_key, list);
            c.Py_DecRef(list);
            c.Py_DecRef(py_key);
            continue; // py_val ownership transferred to list
        }
        c.Py_DecRef(py_key);
        c.Py_DecRef(py_val);
    }

    return dict;
}

fn decodeInPlace(input: []const u8) ![]u8 {
    const buf = try allocator.alloc(u8, input.len);
    var out: usize = 0;
    var i: usize = 0;

    while (i < input.len) {
        if (input[i] == '%' and i + 2 < input.len) {
            const hi = hexVal(input[i + 1]);
            const lo = hexVal(input[i + 2]);
            if (hi != null and lo != null) {
                buf[out] = (hi.? << 4) | lo.?;
                out += 1;
                i += 3;
                continue;
            }
        }
        if (input[i] == '+') {
            buf[out] = ' ';
            out += 1;
            i += 1;
            continue;
        }
        buf[out] = input[i];
        out += 1;
        i += 1;
    }

    // Shrink to actual size
    if (out < buf.len) {
        const result = try allocator.alloc(u8, out);
        @memcpy(result, buf[0..out]);
        allocator.free(buf);
        return result;
    }
    return buf;
}

// ── Cookie Parsing ──────────────────────────────────────────────────────

/// Trim leading/trailing ASCII whitespace from a byte slice.
fn trimWhitespace(s: []const u8) []const u8 {
    var start: usize = 0;
    while (start < s.len and (s[start] == ' ' or s[start] == '\t')) {
        start += 1;
    }
    var end: usize = s.len;
    while (end > start and (s[end - 1] == ' ' or s[end - 1] == '\t')) {
        end -= 1;
    }
    return s[start..end];
}

/// Parse a Cookie header string into a Python dict.
/// Split on ';', then split each pair on '='. Keys and values are trimmed.
/// Values are URL percent-decoded (but '+' is NOT decoded to space for cookies,
/// unlike query strings — cookies use literal '+').
pub fn parse_cookies(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var str_ptr: [*c]const u8 = null;
    var str_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#", &str_ptr, &str_len) == 0) return null;

    const dict = py.newDict() orelse return null;

    if (str_len <= 0) return dict;

    // checked: str_ptr and str_len came together out of one PyArg_ParseTuple "s#" conversion,
    // which fails the call rather than returning a pointer that does not cover its length, and
    // the branch above returns for a non-positive length.
    const input: []const u8 = str_ptr[0..@intCast(str_len)];

    // Split on ';' then each pair on '='
    var pair_it = std.mem.splitScalar(u8, input, ';');
    while (pair_it.next()) |raw_pair| {
        const pair = trimWhitespace(raw_pair);
        if (pair.len == 0) continue;

        var key: []const u8 = undefined;
        var value: []const u8 = "";

        if (std.mem.findScalar(u8, pair, '=')) |eq_pos| {
            key = trimWhitespace(pair[0..eq_pos]);
            value = trimWhitespace(pair[eq_pos + 1 ..]);
        } else {
            key = pair;
        }

        if (key.len == 0) continue;

        // Percent-decode value (cookies use %XX encoding, but '+' stays literal)
        const decoded_val = decodeCookieValue(value) catch continue;
        defer allocator.free(decoded_val);

        // A pair whose name or value is not UTF-8 text is DROPPED: absent,
        // never a value (neither its raw spelling nor a replacement), and never
        // a refusal of the request — a cookie planted from any same-site page
        // must not deny service or change how its siblings read.
        if (!std.unicode.utf8ValidateSlice(key) or !std.unicode.utf8ValidateSlice(decoded_val)) continue;

        const py_key = py.newString(key) orelse {
            c.Py_DecRef(dict);
            return null;
        };
        const py_val = py.newString(decoded_val) orelse {
            c.Py_DecRef(py_key);
            c.Py_DecRef(dict);
            return null;
        };

        // Last cookie with same name wins (standard behavior)
        _ = c.PyDict_SetItem(dict, py_key, py_val);
        c.Py_DecRef(py_key);
        c.Py_DecRef(py_val);
    }

    return dict;
}

/// Decode cookie value: percent-decode %XX sequences, but leave '+' as literal.
fn decodeCookieValue(input: []const u8) ![]u8 {
    const buf = try allocator.alloc(u8, input.len);
    var out: usize = 0;
    var i: usize = 0;

    while (i < input.len) {
        if (input[i] == '%' and i + 2 < input.len) {
            const hi = hexVal(input[i + 1]);
            const lo = hexVal(input[i + 2]);
            if (hi != null and lo != null) {
                buf[out] = (hi.? << 4) | lo.?;
                out += 1;
                i += 3;
                continue;
            }
        }
        // '+' stays literal in cookies (NOT converted to space)
        buf[out] = input[i];
        out += 1;
        i += 1;
    }

    if (out < buf.len) {
        const result = try allocator.alloc(u8, out);
        @memcpy(result, buf[0..out]);
        allocator.free(buf);
        return result;
    }
    return buf;
}

// ── Base Encode/Decode ──────────────────────────────────────────────────────
//
// Arbitrary-base encoder with tiered fast paths:
//   1. Values ≤ u64:  pure native integer math (no Python objects in the loop)
//   2. Values ≤ u128: pure native 128-bit math (single division instruction on aarch64)
//   3. Larger values: fallback to Python PyLong arithmetic
//
// This means typical application IDs (database PKs, random tokens up to 128 bits)
// never touch Python's object system during the encode/decode loop.
//
// base_encode(value: int, alphabet: str) -> str
// base_decode(code: str, alphabet: str) -> int

/// The longest encoded form these two entry points will produce or accept.
///
/// Both directions are quadratic in the number of digits once the value leaves
/// the register fast path: each run of digits costs a pass over every limb of a
/// number that is still growing. The wide path runs that arithmetic natively
/// rather than through Python's number protocol, which took the constant down
/// by orders of magnitude but not the shape — a quarter-megabyte of base-62
/// text is still a quarter-megabyte squared. And `base_decode` is reached from
/// `PublicIDMixin` with an identifier that came out of a URL, so the length is
/// the caller's. CPython drew this line for exactly this reason with
/// `sys.int_max_str_digits` and this matches its default: past it the answer is
/// a `ValueError`, not a slower answer.
pub const MAX_BASE_DIGITS: usize = 4300;

/// The most alphabet BYTES `base_encode` and `base_decode` accept.
///
/// The alphabet is the caller's, it arrives as UTF-8 bytes across the FFI, and
/// a digit in this scheme is ONE BYTE of it: `base` is the byte length and a
/// digit is `alphabet[v % base]`. `base_decode` turns that around with a digit
/// table of one `u8` per possible byte value in which `0xFF` means "this byte
/// is not in the alphabet" — so a digit's VALUE must stay at or below 254, and
/// that is an alphabet of at most 255 bytes.
///
/// One byte more and the byte stored at index 255 reads back as "not in the
/// alphabet", so a code a caller just encoded no longer decodes. Two more and
/// the `usize -> u8` store is the cast `bounds.castSize` exists to forbid: it
/// traps on a checked build and wraps on a release one, mapping two different
/// alphabet bytes onto one digit value — which, for the public identifiers
/// this encodes, is two different ids naming one row.
pub const MAX_BASE_ALPHABET_BYTES: usize = 255;

/// The one refusal both entry points give for an alphabet they cannot
/// represent, so encode and decode can never disagree about what an alphabet
/// is. Returns true when the call must be abandoned; the Python error is
/// already set.
fn refuseAlphabet(comptime who: []const u8, alphabet: []const u8) bool {
    if (alphabet.len < 2) {
        py.setValueError(
            who ++ ": an alphabet of {d} bytes has fewer than the 2 digits a base needs",
            .{alphabet.len},
        );
        return true;
    }
    if (alphabet.len > MAX_BASE_ALPHABET_BYTES) {
        py.setValueError(
            who ++ ": an alphabet of {d} bytes exceeds the {d}-byte limit",
            .{ alphabet.len, MAX_BASE_ALPHABET_BYTES },
        );
        return true;
    }
    return false;
}

/// The widest a u128 can be written in the narrowest base this accepts. Base 2
/// spends one digit per bit, so 128 of them — which the `[64]u8` the callers
/// used to pass could hold exactly half of. The alphabet is the CALLER's and a
/// two-character one is explicitly allowed, so this is not an exotic input:
/// a 128-bit value in base 2 wrote sixty-four bytes past the end of a stack
/// array, and base 3 needs eighty-one. The register fast path now hands
/// `encodeNative128` a value that came out of a u64, so 64 digits is all it
/// spends; the buffer stays sized for the type the function accepts.
const U128_MAX_DIGITS: usize = 128;

/// Pure native encode for values that fit in u128.
///
/// Returns the number of characters written to `buf` (in reverse order), or
/// null when they would not fit. The caller must refuse rather than write a
/// partial number: a truncated digit string is not a shorter answer, it is a
/// DIFFERENT number, and it decodes back to one.
fn encodeNative128(value: u128, alphabet: []const u8, buf: []u8) ?usize {
    // checked: base_encode refuses an alphabet outside two bytes to MAX_BASE_ALPHABET_BYTES
    // before calling this, so the length is far inside u128.
    const base: u128 = @intCast(alphabet.len);
    var v = value;
    var pos: usize = 0;
    while (v > 0) {
        if (pos >= buf.len) return null;
        // checked: a remainder modulo base is in 0..base-1, which is a valid index into an
        // alphabet of exactly base characters.
        buf[pos] = alphabet[@intCast(v % base)];
        v /= base;
        pos += 1;
    }
    return pos;
}

/// Pure native decode for encoded strings that will fit in u128.
/// Returns null if overflow would occur, signaling caller to use PyLong fallback.
// bounded: one entry per possible byte value, indexed only by a byte read out of the input - so
// every index is in range by the type of the index - and filled from an alphabet base_decode
// refuses above MAX_BASE_ALPHABET_BYTES bytes, so 0xFF still means "not in the alphabet".
fn decodeNative128(code: []const u8, lookup: *const [256]u8, base_val: u128) ?u128 {
    var result: u128 = 0;
    for (code) |ch| {
        const idx = lookup[ch];
        if (idx == 0xFF) return null; // invalid char — caller handles error

        // Check for overflow before multiply
        if (result > std.math.maxInt(u128) / base_val) return null;
        const mul = result *% base_val;
        const add = mul +% @as(u128, idx);
        if (add < mul) return null; // overflow on add
        result = add;
    }
    return result;
}

// ── the wide path: base conversion in native limbs ──────────────────────────
//
// Above 64 bits the value no longer fits a machine register, and the way that
// used to be handled was to leave the arithmetic to Python: one
// `PyNumber_Divmod` per output digit on the way out and one `PyNumber_Multiply`
// per input digit on the way back, each of them allocating a tuple and a bignum.
// A signed session token's payload is 264 bits and is base62-encoded twice, so
// minting one token paid for about ninety of those allocations to convert a
// number that is five machine words long.
//
// The value crosses the FFI once instead, as little-endian bytes, and the
// conversion runs on an array of 64-bit limbs: repeated division by the largest
// power of the base that fits in a limb, which yields a whole run of digits per
// pass over the number.

/// The flag word `PyLong_AsNativeBytes` and `PyLong_FromUnsignedNativeBytes`
/// take for the buffer shape the limb array reads and writes: little-endian
/// (bit 0), unsigned rather than two's complement (bit 2).
const NATIVE_BYTES_LE_UNSIGNED: c_int = 1 | 4;

/// The widest integer magnitude, in bytes, the wide path will convert.
///
/// This is not a new ceiling, it is `MAX_BASE_DIGITS` restated in bytes. A
/// value that can be written in at most 4300 digits is smaller than
/// `base ** 4300`, and the largest base either entry point accepts is
/// `MAX_BASE_ALPHABET_BYTES`; `255 ** 4300` is under `2 ** 34376`, which is
/// 4297 bytes. Rounding that up to a whole number of 64-bit limbs gives the
/// number below, so every value the digit ceiling admits is convertible here,
/// and a value too wide for this buffer is a value that needs more than 4300
/// digits in every base this accepts — which is the refusal it already got,
/// now given from one measurement instead of after 4300 bignum divisions.
const MAX_BASE_VALUE_BYTES: usize = 4352;

/// The same ceiling counted in the 64-bit limbs the conversion runs on.
const MAX_BASE_VALUE_LIMBS: usize = MAX_BASE_VALUE_BYTES / 8;

/// The largest power of `base` that fits in one limb, and how many digits of
/// `base` that power is worth.
///
/// Dividing the whole number by this instead of by `base` turns one pass over
/// the limbs into a whole run of digits — ten of them for base 62 — so the
/// cost of the conversion drops by that factor. `base` is at least 2, so the
/// answer is always at least `2 ** 63`.
const BaseChunk = struct { power: u64, digits: usize };

fn baseChunk(base: u64) BaseChunk {
    var power: u64 = base;
    var digits: usize = 1;
    while (true) {
        const next = @mulWithOverflow(power, base);
        if (next[1] != 0) break;
        power = next[0];
        digits += 1;
    }
    return .{ .power = power, .digits = digits };
}

/// Write the number held in `limbs` (little-endian, 64 bits each) as digits of
/// `alphabet`, least significant digit first, into `out`.
///
/// `limbs` is consumed: each pass divides the number in place. Returns the
/// number of digits written, or null when the number needs more of them than
/// `out` can hold — which the caller must turn into a refusal rather than a
/// short answer, because a truncated digit string is a different number that
/// decodes back to something plausible.
fn encodeLimbs(limbs: []u64, alphabet: []const u8, out: []u8) ?usize {
    // checked: base_encode refuses an alphabet outside two bytes to
    // MAX_BASE_ALPHABET_BYTES before calling this, so the length is far inside u64.
    const base: u64 = @intCast(alphabet.len);
    const chunk = baseChunk(base);
    const divisor: u128 = chunk.power;

    var top: usize = limbs.len;
    while (top > 0 and limbs[top - 1] == 0) top -= 1;

    var pos: usize = 0;
    while (top > 0) {
        var rem: u64 = 0;
        var i: usize = top;
        while (i > 0) {
            i -= 1;
            const cur = (@as(u128, rem) << 64) | @as(u128, limbs[i]);
            // checked: the remainder carried in is below the divisor, so the numerator is
            // below `divisor * 2**64` and the quotient is below 2**64.
            limbs[i] = @intCast(cur / divisor);
            // checked: a remainder modulo a u64 divisor is itself below 2**64.
            rem = @intCast(cur % divisor);
        }
        while (top > 0 and limbs[top - 1] == 0) top -= 1;

        // A pass that left something behind owes a full run of digits, leading
        // zeros included — they are interior digits of the answer. The pass
        // that emptied the number stops at its most significant digit.
        if (top > 0) {
            var d: usize = 0;
            while (d < chunk.digits) : (d += 1) {
                if (pos >= out.len) return null;
                // checked: a remainder modulo base indexes an alphabet of exactly base bytes.
                out[pos] = alphabet[@intCast(rem % base)];
                rem /= base;
                pos += 1;
            }
        } else {
            while (rem > 0) {
                if (pos >= out.len) return null;
                // checked: a remainder modulo base indexes an alphabet of exactly base bytes.
                out[pos] = alphabet[@intCast(rem % base)];
                rem /= base;
                pos += 1;
            }
        }
    }
    return pos;
}

const LimbDecodeError = error{
    /// A byte of the code is not in the alphabet.
    InvalidDigit,
    /// The value would need more limbs than the caller supplied.
    TooWide,
};

/// Accumulate the digits of `code` into `limbs` (little-endian, 64 bits each)
/// and return how many limbs the value occupies.
///
/// Digits are taken a run at a time — as many as fit one limb in this base —
/// so the number is multiplied and added once per run rather than once per
/// digit. `limbs` need not be zeroed: only the limbs this reports are written.
fn decodeLimbs(
    code: []const u8,
    lookup: *const [256]u8,
    base: u64,
    limbs: []u64,
) LimbDecodeError!usize {
    const chunk = baseChunk(base);
    var top: usize = 0;
    var i: usize = 0;
    while (i < code.len) {
        var acc: u64 = 0;
        var mul: u64 = 1;
        var taken: usize = 0;
        while (taken < chunk.digits and i < code.len) : (i += 1) {
            const idx = lookup[code[i]];
            if (idx == 0xFF) return error.InvalidDigit;
            acc = acc * base + idx;
            mul *= base;
            taken += 1;
        }

        // limbs = limbs * mul + acc, one limb at a time. `mul` is at most the
        // largest power of the base that fits a limb and every limb is below
        // 2**64, so the product plus the carry stays inside u128.
        var carry: u128 = acc;
        var j: usize = 0;
        while (j < top) : (j += 1) {
            const prod = @as(u128, limbs[j]) * @as(u128, mul) + carry;
            // checked: the truncation IS the split — the low 64 bits stay in this limb and
            // the shift below carries the rest into the next one.
            limbs[j] = @truncate(prod);
            carry = prod >> 64;
        }
        while (carry > 0) {
            if (top >= limbs.len) return error.TooWide;
            // checked: same split as above, on the carry that is becoming a new top limb.
            limbs[top] = @truncate(carry);
            carry >>= 64;
            top += 1;
        }
    }
    return top;
}

pub fn base_encode(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var value_obj: ?*c.PyObject = null;
    var alpha_ptr: [*c]const u8 = null;
    var alpha_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "Os#", &value_obj, &alpha_ptr, &alpha_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion; the length is a non-negative Py_ssize_t and refuseAlphabet below refuses a
    // length outside two bytes to MAX_BASE_ALPHABET_BYTES.
    const alphabet: []const u8 = alpha_ptr[0..@intCast(alpha_len)];
    if (refuseAlphabet("base_encode", alphabet)) return null;

    // Try to extract as u64 first (covers ~99% of real-world IDs)
    const as_u64 = c.PyLong_AsUnsignedLongLong(value_obj);
    if (c.PyErr_Occurred() == null) {
        // Fast path: value fits in u64 — pure native math
        if (as_u64 == 0) return py.newString(alphabet[0..1]);

        // bounded: U128_MAX_DIGITS is the widest any u128 can be written in the
        // narrowest base this accepts, and encodeNative128 refuses past the end
        // rather than writing a different number.
        var buf: [U128_MAX_DIGITS]u8 = undefined;
        const n = encodeNative128(@intCast(as_u64), alphabet, &buf) orelse {
            c.PyErr_SetString(c.PyExc_ValueError, "Encoded value does not fit");
            return null;
        };

        // Reverse
        var lo: usize = 0;
        var hi: usize = n - 1;
        while (lo < hi) {
            const tmp = buf[lo];
            buf[lo] = buf[hi];
            buf[hi] = tmp;
            lo += 1;
            hi -= 1;
        }
        return py.newString(buf[0..n]);
    }

    // Clear the OverflowError from PyLong_AsUnsignedLongLong
    c.PyErr_Clear();

    // Check for negative (PyLong_AsUnsignedLongLong fails for negative too)
    const py_zero = c.PyLong_FromLong(0) orelse return null;
    defer c.Py_DECREF(py_zero);
    const neg_cmp = c.PyObject_RichCompareBool(value_obj, py_zero, c.Py_LT);
    if (neg_cmp < 0) return null;
    if (neg_cmp == 1) {
        c.PyErr_SetString(c.PyExc_ValueError, "Cannot encode negative value");
        return null;
    }

    // Wide path: everything above 64 bits. The magnitude crosses the FFI once,
    // as little-endian bytes, and the conversion runs in native limbs — no
    // Python object is built per digit, at any width.
    const need = c.PyLong_AsNativeBytes(value_obj, null, 0, NATIVE_BYTES_LE_UNSIGNED);
    if (need < 0) return null;
    // checked: PyLong_AsNativeBytes answers with a byte count or a negative value, and the
    // negative values returned on the line above.
    const need_bytes: usize = @intCast(need);
    const want_bytes = std.mem.alignForward(usize, need_bytes, 8);
    if (want_bytes > MAX_BASE_VALUE_BYTES) {
        py.setValueError(
            "base_encode: value needs more than {d} digits in this alphabet",
            .{MAX_BASE_DIGITS},
        );
        return null;
    }

    // bounded: MAX_BASE_VALUE_BYTES, which the line above refuses past — and which is
    // MAX_BASE_DIGITS restated in bytes, so a value that does not fit here is a value the
    // digit ceiling refuses anyway.
    var mag: [MAX_BASE_VALUE_BYTES]u8 = undefined;
    const wrote = c.PyLong_AsNativeBytes(
        value_obj,
        &mag,
        // checked: want_bytes is at most MAX_BASE_VALUE_BYTES by the refusal above, which is
        // far inside Py_ssize_t.
        @intCast(want_bytes),
        NATIVE_BYTES_LE_UNSIGNED,
    );
    if (wrote < 0) return null;
    // A value that needed more room than the buffer it was asked to fill was truncated, and a
    // truncated magnitude encodes to a different number. Refuse it the same way.
    if (wrote > @as(c.Py_ssize_t, @intCast(want_bytes))) {
        py.setValueError(
            "base_encode: value needs more than {d} digits in this alphabet",
            .{MAX_BASE_DIGITS},
        );
        return null;
    }

    // bounded: MAX_BASE_VALUE_LIMBS is MAX_BASE_VALUE_BYTES counted in 64-bit limbs, and
    // want_bytes is at most MAX_BASE_VALUE_BYTES.
    var limbs: [MAX_BASE_VALUE_LIMBS]u64 = undefined;
    const limb_count = want_bytes / 8;
    var li: usize = 0;
    while (li < limb_count) : (li += 1) {
        limbs[li] = std.mem.readInt(u64, mag[li * 8 ..][0..8], .little);
    }

    // bounded: MAX_BASE_DIGITS — encodeLimbs refuses past the end of this buffer rather than
    // writing a shorter, different number, and that refusal IS the digit ceiling.
    var out: [MAX_BASE_DIGITS]u8 = undefined;
    const n = encodeLimbs(limbs[0..limb_count], alphabet, &out) orelse {
        py.setValueError(
            "base_encode: value needs more than {d} digits in this alphabet",
            .{MAX_BASE_DIGITS},
        );
        return null;
    };
    if (n == 0) return py.newString(alphabet[0..1]);

    var lo: usize = 0;
    var hi: usize = n - 1;
    while (lo < hi) {
        const tmp = out[lo];
        out[lo] = out[hi];
        out[hi] = tmp;
        lo += 1;
        hi -= 1;
    }
    return py.newString(out[0..n]);
}

pub fn base_decode(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var code_ptr: [*c]const u8 = null;
    var code_len: c.Py_ssize_t = 0;
    var alpha_ptr: [*c]const u8 = null;
    var alpha_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "s#s#", &code_ptr, &code_len, &alpha_ptr, &alpha_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length.
    const code: []const u8 = code_ptr[0..@intCast(code_len)];
    // checked: the pointer and the length came together out of the same PyArg_ParseTuple "s#s#"
    // conversion.
    const alphabet: []const u8 = alpha_ptr[0..@intCast(alpha_len)];
    if (refuseAlphabet("base_decode", alphabet)) return null;
    const base_val: usize = alphabet.len;

    if (code.len == 0) {
        c.PyErr_SetString(c.PyExc_ValueError, "Cannot decode empty string");
        return null;
    }
    // The code came from outside the process — from a URL path segment, by way
    // of PublicIDMixin — so its length is the caller's choice, and the wide
    // path below is a pass over every limb of a still-growing number per run of
    // digits. That is quadratic however fast each pass is, so a quarter-megabyte
    // of digits is a quarter-megabyte squared, from one request. Refuse above
    // the ceiling instead.
    if (code.len > MAX_BASE_DIGITS) {
        py.setValueError(
            "base_decode: {d} digits exceeds the {d}-digit limit",
            .{ code.len, MAX_BASE_DIGITS },
        );
        return null;
    }

    // Build lookup table: char -> index (256 entries, 0xFF = not found)
    // bounded: one entry per possible byte value, indexed only by bytes of the alphabet - so
    // every index is in range by its type - and holding a digit VALUE that refuseAlphabet has
    // already capped at MAX_BASE_ALPHABET_BYTES - 1, which leaves 0xFF meaning "not in the
    // alphabet" rather than naming a digit.
    var lookup: [256]u8 = @splat(0xFF);
    for (alphabet, 0..) |ch, idx| {
        lookup[ch] = @intCast(idx);
    }

    // Fast path: try native u128 decode (covers up to ~22 base-62 chars or ~25 base-32 chars)
    const native_result = decodeNative128(code, &lookup, @intCast(base_val));
    if (native_result) |val| {
        if (val <= std.math.maxInt(u64)) {
            // Fits in u64 — direct PyLong creation, no arithmetic
            // checked: the branch above took this arm only when the value is at most maxInt(u64).
            return c.PyLong_FromUnsignedLongLong(@intCast(val));
        }
        // u128 but > u64: hand CPython the sixteen bytes rather than building
        // the halves and shifting them together with the number protocol.
        // bounded: sixteen bytes is what a u128 is.
        var wide: [16]u8 = undefined;
        std.mem.writeInt(u128, &wide, val, .little);
        return c.PyLong_FromUnsignedNativeBytes(&wide, wide.len, NATIVE_BYTES_LE_UNSIGNED);
    }

    // Wide path: a value above 128 bits, or a code with a byte that is not in
    // the alphabet. The digits go into native limbs and the result crosses the
    // FFI once, so no Python object is built per input digit.
    //
    // bounded: MAX_BASE_VALUE_LIMBS. A code of at most MAX_BASE_DIGITS digits — refused above
    // this — in a base of at most MAX_BASE_ALPHABET_BYTES is under 2**34376, which is 538
    // limbs; decodeLimbs reports error.TooWide rather than writing past the end if that
    // reasoning is ever wrong.
    var limbs: [MAX_BASE_VALUE_LIMBS]u64 = undefined;
    // checked: refuseAlphabet accepted this alphabet, so its length is between 2 and
    // MAX_BASE_ALPHABET_BYTES.
    const top = decodeLimbs(code, &lookup, @intCast(base_val), &limbs) catch |err| switch (err) {
        error.InvalidDigit => {
            c.PyErr_SetString(c.PyExc_ValueError, "Invalid character in encoded string");
            return null;
        },
        error.TooWide => {
            py.setValueError(
                "base_decode: {d} digits exceeds the {d}-digit limit",
                .{ code.len, MAX_BASE_DIGITS },
            );
            return null;
        },
    };

    // bounded: MAX_BASE_VALUE_BYTES, which is MAX_BASE_VALUE_LIMBS limbs of eight bytes, and
    // `top` is at most MAX_BASE_VALUE_LIMBS by decodeLimbs' own refusal.
    var bytes: [MAX_BASE_VALUE_BYTES]u8 = undefined;
    var bi: usize = 0;
    while (bi < top) : (bi += 1) {
        std.mem.writeInt(u64, bytes[bi * 8 ..][0..8], limbs[bi], .little);
    }
    return c.PyLong_FromUnsignedNativeBytes(&bytes, top * 8, NATIVE_BYTES_LE_UNSIGNED);
}

// ── the same conversion with no Python integer at either end ────────────────
//
// Everything the platform base62-encodes is BYTES: a token's obfuscated
// payload, its truncated HMAC, a random public identifier. The integer in the
// middle was never wanted — it existed because the only entry point took one,
// so the Python side spelled `int.from_bytes(data, "big")` to build a bignum
// the native side immediately took apart again.
//
// That line does not scale. `int.from_bytes` is a classmethod reached by name
// on the `int` TYPE, so every call walks the type's dictionary and allocates a
// bound method, and a token pays it twice: measured across twenty-four threads
// it ran BACKWARDS, 6.94 million a second on one thread down to 4.61 million on
// twenty-four, at eight per cent of the machine's own control.
//
// These two take and give the bytes directly. A value is big-endian, most
// significant byte first, leading zero bytes carrying no magnitude — the same
// reading `int.from_bytes(data, "big")` gives them — and the conversion is the
// limb arithmetic above, unchanged.

/// Write the number held in `limbs` (little-endian, 64 bits each) as a Python
/// `bytes` in minimal big-endian form: most significant byte first, no leading
/// zero byte, and empty for zero — which is what `int.to_bytes` produces at the
/// length `int.bit_length()` implies, so the two readings agree.
fn minimalBigEndianBytes(limbs: []const u64) ?*c.PyObject {
    // bounded: MAX_BASE_VALUE_BYTES, which is MAX_BASE_VALUE_LIMBS limbs of eight bytes, and
    // every caller passes a slice of a limb array of exactly that many.
    var be: [MAX_BASE_VALUE_BYTES]u8 = undefined;
    const total = limbs.len * 8;
    for (limbs, 0..) |limb, i| {
        // Limb i holds the i-th least significant eight bytes, so it lands at
        // the tail of the big-endian answer.
        std.mem.writeInt(u64, be[total - (i + 1) * 8 ..][0..8], limb, .big);
    }
    var start: usize = 0;
    while (start < total and be[start] == 0) start += 1;
    return py.newBytes(be[start..total]);
}

/// base_encode_bytes(data: bytes, alphabet: str) -> str
///
/// `data` read as a big-endian unsigned integer, written in `alphabet`. Leading
/// zero bytes carry no magnitude, and empty or all-zero input is the alphabet's
/// zero digit — the same answer `base_encode(int.from_bytes(data, "big"), ...)`
/// gives, without the integer.
pub fn base_encode_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var data_ptr: [*c]const u8 = null;
    var data_len: c.Py_ssize_t = 0;
    var alpha_ptr: [*c]const u8 = null;
    var alpha_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "y#s#", &data_ptr, &data_len, &alpha_ptr, &alpha_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "y#s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length. An empty bytes can give a null pointer, so the empty slice is spelled out.
    const data: []const u8 = if (data_len == 0) &.{} else data_ptr[0..@intCast(data_len)];
    // checked: the pointer and the length came together out of the same PyArg_ParseTuple "y#s#"
    // conversion.
    const alphabet: []const u8 = alpha_ptr[0..@intCast(alpha_len)];
    if (refuseAlphabet("base_encode_bytes", alphabet)) return null;

    var start: usize = 0;
    while (start < data.len and data[start] == 0) start += 1;
    const mag = data[start..];
    if (mag.len == 0) return py.newString(alphabet[0..1]);

    // Anything that fits sixteen bytes converts in registers, which is every
    // truncated HMAC and every random identifier the platform mints.
    if (mag.len <= 16) {
        var value: u128 = 0;
        for (mag) |b| value = (value << 8) | b;
        // bounded: U128_MAX_DIGITS is the widest any u128 can be written in the narrowest base
        // this accepts, and encodeNative128 refuses past the end rather than writing a
        // different number.
        var buf: [U128_MAX_DIGITS]u8 = undefined;
        const n = encodeNative128(value, alphabet, &buf) orelse {
            c.PyErr_SetString(c.PyExc_ValueError, "Encoded value does not fit");
            return null;
        };
        std.mem.reverse(u8, buf[0..n]);
        return py.newString(buf[0..n]);
    }

    if (mag.len > MAX_BASE_VALUE_BYTES) {
        py.setValueError(
            "base_encode_bytes: value needs more than {d} digits in this alphabet",
            .{MAX_BASE_DIGITS},
        );
        return null;
    }

    // The limb arithmetic reads little-endian, so the magnitude goes in
    // reversed and the tail of the top limb is zero-filled.
    const want_bytes = std.mem.alignForward(usize, mag.len, 8);
    // bounded: MAX_BASE_VALUE_BYTES, which the refusal above is past, and want_bytes rounds
    // mag.len up to a whole limb — MAX_BASE_VALUE_BYTES is itself a whole number of limbs.
    var le: [MAX_BASE_VALUE_BYTES]u8 = undefined;
    for (mag, 0..) |b, i| le[mag.len - 1 - i] = b;
    @memset(le[mag.len..want_bytes], 0);

    // bounded: MAX_BASE_VALUE_LIMBS is MAX_BASE_VALUE_BYTES counted in 64-bit limbs, and
    // want_bytes is at most MAX_BASE_VALUE_BYTES.
    var limbs: [MAX_BASE_VALUE_LIMBS]u64 = undefined;
    const limb_count = want_bytes / 8;
    var li: usize = 0;
    while (li < limb_count) : (li += 1) {
        limbs[li] = std.mem.readInt(u64, le[li * 8 ..][0..8], .little);
    }

    // bounded: MAX_BASE_DIGITS — encodeLimbs refuses past the end of this buffer rather than
    // writing a shorter, different number, and that refusal IS the digit ceiling.
    var out: [MAX_BASE_DIGITS]u8 = undefined;
    const n = encodeLimbs(limbs[0..limb_count], alphabet, &out) orelse {
        py.setValueError(
            "base_encode_bytes: value needs more than {d} digits in this alphabet",
            .{MAX_BASE_DIGITS},
        );
        return null;
    };
    if (n == 0) return py.newString(alphabet[0..1]);
    std.mem.reverse(u8, out[0..n]);
    return py.newString(out[0..n]);
}

/// base_decode_bytes(code: str, alphabet: str) -> bytes
///
/// The inverse of `base_encode_bytes`: the value `code` denotes, as minimal
/// big-endian bytes — no leading zero byte, and empty for zero. That is exactly
/// `value.to_bytes((value.bit_length() + 7) // 8, "big")`, which is what the
/// callers of `base_decode` wrote after it and what they no longer need a
/// Python integer to reach.
pub fn base_decode_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var code_ptr: [*c]const u8 = null;
    var code_len: c.Py_ssize_t = 0;
    var alpha_ptr: [*c]const u8 = null;
    var alpha_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "s#s#", &code_ptr, &code_len, &alpha_ptr, &alpha_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length.
    const code: []const u8 = code_ptr[0..@intCast(code_len)];
    // checked: the pointer and the length came together out of the same PyArg_ParseTuple "s#s#"
    // conversion.
    const alphabet: []const u8 = alpha_ptr[0..@intCast(alpha_len)];
    if (refuseAlphabet("base_decode_bytes", alphabet)) return null;
    const base_val: usize = alphabet.len;

    if (code.len == 0) {
        c.PyErr_SetString(c.PyExc_ValueError, "Cannot decode empty string");
        return null;
    }
    // The code came from outside the process — a signed cookie, an API key, a
    // URL path segment — so its length is an attacker's choice, and the wide
    // path is a pass over every limb of a still-growing number per run of
    // digits. Refuse above the ceiling rather than answer quadratically.
    if (code.len > MAX_BASE_DIGITS) {
        py.setValueError(
            "base_decode_bytes: {d} digits exceeds the {d}-digit limit",
            .{ code.len, MAX_BASE_DIGITS },
        );
        return null;
    }

    // bounded: one entry per possible byte value, indexed only by bytes of the alphabet or of
    // the code - so every index is in range by its type - and holding a digit VALUE that
    // refuseAlphabet has already capped at MAX_BASE_ALPHABET_BYTES - 1, which leaves 0xFF
    // meaning "not in the alphabet" rather than naming a digit.
    var lookup: [256]u8 = @splat(0xFF);
    for (alphabet, 0..) |ch, idx| {
        lookup[ch] = @intCast(idx);
    }

    // checked: refuseAlphabet accepted this alphabet, so its length is between 2 and
    // MAX_BASE_ALPHABET_BYTES.
    if (decodeNative128(code, &lookup, @intCast(base_val))) |val| {
        // bounded: sixteen bytes is what a u128 is.
        var wide: [16]u8 = undefined;
        std.mem.writeInt(u128, &wide, val, .big);
        var first: usize = 0;
        while (first < wide.len and wide[first] == 0) first += 1;
        return py.newBytes(wide[first..]);
    }

    // bounded: MAX_BASE_VALUE_LIMBS. A code of at most MAX_BASE_DIGITS digits — refused above
    // this — in a base of at most MAX_BASE_ALPHABET_BYTES is under 2**34376, which is 538
    // limbs; decodeLimbs reports error.TooWide rather than writing past the end if that
    // reasoning is ever wrong.
    var limbs: [MAX_BASE_VALUE_LIMBS]u64 = undefined;
    // checked: refuseAlphabet accepted this alphabet, so its length is between 2 and
    // MAX_BASE_ALPHABET_BYTES.
    const top = decodeLimbs(code, &lookup, @intCast(base_val), &limbs) catch |err| switch (err) {
        error.InvalidDigit => {
            c.PyErr_SetString(c.PyExc_ValueError, "Invalid character in encoded string");
            return null;
        },
        error.TooWide => {
            py.setValueError(
                "base_decode_bytes: {d} digits exceeds the {d}-digit limit",
                .{ code.len, MAX_BASE_DIGITS },
            );
            return null;
        },
    };
    return minimalBigEndianBytes(limbs[0..top]);
}

// ── the limb arithmetic, on its own ─────────────────────────────────────────
//
// These drive `encodeLimbs` and `decodeLimbs` without CPython in the way, on
// vectors whose answers are known by hand. Everything about the wide path that
// can be wrong — the digit run a pass owes, the interior zeros inside it, the
// carry out of the top limb — is arithmetic that lives entirely here.

// bounded: one entry per possible byte value, which is every index a byte can name.
fn testDigitLookup(alphabet: []const u8) [256]u8 {
    // bounded: one entry per possible byte value, indexed only by a byte of the alphabet, so
    // every index is in range by the type of the index.
    var lookup: [256]u8 = @splat(0xFF);
    for (alphabet, 0..) |ch, idx| lookup[ch] = @intCast(idx);
    return lookup;
}

test "baseChunk takes the largest power of the base that fits a limb" {
    // Base 62: 62**10 is under 2**64 and 62**11 is over it.
    const b62 = baseChunk(62);
    try std.testing.expectEqual(@as(usize, 10), b62.digits);
    try std.testing.expectEqual(@as(u64, 839299365868340224), b62.power);

    // Base 2 is the narrowest alphabet accepted, and is the case that makes the
    // divisor as large as it ever gets relative to the base.
    const b2 = baseChunk(2);
    try std.testing.expectEqual(@as(usize, 63), b2.digits);
    try std.testing.expectEqual(@as(u64, 1) << 63, b2.power);

    // Base 255 is the widest alphabet accepted; 255**8 still fits a limb.
    const b255 = baseChunk(255);
    try std.testing.expectEqual(@as(usize, 8), b255.digits);
    // and one more of them does not, which is what "largest" has to mean.
    try std.testing.expect(b255.power > std.math.maxInt(u64) / 255);
}

test "encodeLimbs writes a two-limb value digit for digit" {
    const alphabet = "0123456789";
    // 2**64 exactly: the case where the low limb is zero and the digits of the
    // answer run straight through that zero.
    var limbs = [_]u64{ 0, 1 };
    var out: [64]u8 = undefined;
    const n = encodeLimbs(&limbs, alphabet, &out).?;
    std.mem.reverse(u8, out[0..n]);
    try std.testing.expectEqualStrings("18446744073709551616", out[0..n]);
}

test "encodeLimbs keeps the zeros inside a digit run" {
    const alphabet = "0123456789";
    // 10**20 + 1 — a value whose decimal form is a single one, eighteen zeros
    // and a one, so a pass that emitted only the significant digits of its
    // remainder would drop the interior zeros and answer with a shorter,
    // different number.
    const value: u128 = 100000000000000000000 + 1;
    var limbs = [_]u64{
        @truncate(value),
        @truncate(value >> 64),
    };
    var out: [64]u8 = undefined;
    const n = encodeLimbs(&limbs, alphabet, &out).?;
    std.mem.reverse(u8, out[0..n]);
    try std.testing.expectEqualStrings("100000000000000000001", out[0..n]);
}

test "encodeLimbs refuses rather than writing a shorter number" {
    const alphabet = "01";
    var limbs = [_]u64{ 0, 1 };
    // 2**64 needs 65 binary digits; a buffer of 64 must refuse, not truncate.
    var out: [64]u8 = undefined;
    try std.testing.expectEqual(@as(?usize, null), encodeLimbs(&limbs, alphabet, &out));
}

test "decodeLimbs carries out of the top limb" {
    const alphabet = "0123456789";
    const lookup = testDigitLookup(alphabet);
    var limbs: [8]u64 = undefined;
    const top = try decodeLimbs("18446744073709551616", &lookup, 10, &limbs);
    try std.testing.expectEqual(@as(usize, 2), top);
    try std.testing.expectEqual(@as(u64, 0), limbs[0]);
    try std.testing.expectEqual(@as(u64, 1), limbs[1]);
}

test "decodeLimbs names the byte that is not a digit" {
    const alphabet = "0123456789";
    const lookup = testDigitLookup(alphabet);
    var limbs: [8]u64 = undefined;
    try std.testing.expectError(
        error.InvalidDigit,
        decodeLimbs("123z456", &lookup, 10, &limbs),
    );
}

test "decodeLimbs refuses a value wider than the limbs it was given" {
    const alphabet = "01";
    const lookup = testDigitLookup(alphabet);
    var limbs: [1]u64 = undefined;
    try std.testing.expectError(
        error.TooWide,
        decodeLimbs("1" ++ repeat("0", 64), &lookup, 2, &limbs),
    );
}

test "the two halves are each other's inverse across every base" {
    const digits = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ";
    var base: usize = 2;
    while (base <= digits.len) : (base += 1) {
        const alphabet = digits[0..base];
        const lookup = testDigitLookup(alphabet);

        // A value with a set bit in every limb, so the carry path runs.
        var limbs = [_]u64{
            0xDEADBEEFCAFEBABE,
            0x0123456789ABCDEF,
            0xFFFFFFFFFFFFFFFF,
            0x0000000000000001,
        };
        const original = limbs;

        var out: [512]u8 = undefined;
        const n = encodeLimbs(&limbs, alphabet, &out).?;
        std.mem.reverse(u8, out[0..n]);

        var back: [8]u64 = undefined;
        const top = try decodeLimbs(out[0..n], &lookup, @intCast(base), &back);
        try std.testing.expectEqual(@as(usize, 4), top);
        try std.testing.expectEqualSlices(u64, original[0..], back[0..top]);
    }
}

// ── xor_bytes ───────────────────────────────────────────────────────────────
//
// XOR data bytes with a cyclically repeating mask.
// SIMD: processes 32 bytes/cycle when mask is exactly 32 bytes (common case:
// HMAC-SHA256 produces 32-byte masks). Falls back to 16-byte and scalar
// for other mask sizes and tails.
//
// Python signature: xor_bytes(data: bytes, mask: bytes) -> bytes
// The mask repeats cyclically to cover the full data length.

pub fn xor_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var data_ptr: [*c]const u8 = null;
    var data_len: c.Py_ssize_t = 0;
    var mask_ptr: [*c]const u8 = null;
    var mask_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "y#y#", &data_ptr, &data_len, &mask_ptr, &mask_len) == 0)
        return null;

    const dlen: usize = @intCast(data_len);
    const mlen: usize = @intCast(mask_len);

    if (mlen == 0) {
        c.PyErr_SetString(c.PyExc_ValueError.?, "mask must not be empty");
        return null;
    }

    // Empty data → empty bytes
    if (dlen == 0)
        return py.newBytes(&.{});

    const data: [*]const u8 = @ptrCast(data_ptr);
    const mask: [*]const u8 = @ptrCast(mask_ptr);

    const buf = allocator.alloc(u8, dlen) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer allocator.free(buf);

    // Fast path: 32-byte mask (HMAC-SHA256 output) — no modulo needed
    if (mlen == 32) {
        xor_mask32(buf.ptr, data, mask, dlen);
    } else {
        xor_generic(buf.ptr, data, mask, dlen, mlen);
    }

    return py.newBytes(buf[0..dlen]);
}

/// XOR with exactly 32-byte mask — SIMD 32 bytes/cycle, no modulo.
fn xor_mask32(out: [*]u8, data: [*]const u8, mask: [*]const u8, len: usize) void {
    const Block32 = @Vector(32, u8);
    const mask_v: Block32 = mask[0..32].*;
    var i: usize = 0;

    // SIMD: 32 bytes at a time, mask repeats perfectly
    while (i + 32 <= len) : (i += 32) {
        const chunk: Block32 = data[i..][0..32].*;
        const result = chunk ^ mask_v;
        out[i..][0..32].* = result;
    }

    // Scalar tail (< 32 bytes)
    while (i < len) : (i += 1) {
        out[i] = data[i] ^ mask[i % 32];
    }
}

/// XOR with arbitrary-length mask — 16-byte SIMD where possible.
fn xor_generic(out: [*]u8, data: [*]const u8, mask: [*]const u8, dlen: usize, mlen: usize) void {
    const Block16 = @Vector(16, u8);
    var i: usize = 0;

    // If mask >= 16 bytes, use SIMD for aligned mask chunks
    if (mlen >= 16) {
        while (i + 16 <= dlen) {
            // Build 16-byte mask chunk with cyclic wrap
            // bounded: one sixteen-byte SIMD lane of the cyclic mask; the branch this sits in
            // is entered only when the mask is at least sixteen bytes, and the fill below wraps
            // within the mask's own length.
            var mask_chunk: [16]u8 = undefined;
            const base = i % mlen;
            if (base + 16 <= mlen) {
                // Contiguous: fast copy
                mask_chunk = mask[base..][0..16].*;
            } else {
                // Wraps around: byte-by-byte
                for (&mask_chunk, 0..) |*b, j| {
                    b.* = mask[(base + j) % mlen];
                }
            }

            const data_v: Block16 = data[i..][0..16].*;
            const mask_v: Block16 = mask_chunk;
            const result = data_v ^ mask_v;
            out[i..][0..16].* = result;
            i += 16;
        }
    }

    // Scalar tail
    while (i < dlen) : (i += 1) {
        out[i] = data[i] ^ mask[i % mlen];
    }
}
