// json_parser.zig — SIMD-accelerated JSON parser → Python objects.
//
// Converts JSON text from PostgreSQL JSONB columns into Python dict/list/str/
// int/float/bool/None — no intermediate Zig data structures, no Python
// json.loads() call. Goes straight from bytes to PyObject*.
//
// Uses SIMD primitives from simd_json_parser.zig:
//   - skipWhitespaceSIMD: 16-byte SIMD whitespace scanning
//   - extractString: 32-byte SIMD quote/backslash scanning
//   - parseInteger: 8-digit SIMD parallel digit processing
//   - processEscapes: escape sequence handling

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const simd = @import("dhi/simd_json_parser.zig");

const allocator = std.heap.c_allocator;

// ── Nesting depth policy (DoS bound, not a stack crutch) ─────────────────────
//
// The value parser below is ITERATIVE: container nesting is tracked on an
// explicit heap-backed stack (see FrameStack), NOT on the native call stack, so
// parse depth is bounded by heap memory rather than by the worker's C stack.
// A 50k-deep array therefore parses without ever overrunning the stack.
//
// We STILL enforce a depth bound, but as a deliberate resource/DoS policy:
// an over-deep document builds a correspondingly deep *Python* object graph,
// and later operations on it (traversal, serialization, deallocation, GC) walk
// CPython's own C stack. Bounding depth keeps that downstream object graph
// within what CPython safely handles and turns a pathological body into an
// ordinary parse ERROR (→ HTTP 400 / WS error) instead of a crash anywhere in
// the pipeline.
//
// Default is aligned with CPython's default recursion limit (1000): deep enough
// for any realistic payload, shallow enough that downstream Python recursion
// stays safe. Override via HYPER_JSON_MAX_DEPTH, clamped to a sane ceiling.
const default_max_depth: u32 = 1000;
const max_depth_ceiling: u32 = 10000;

// Cached, lazily-resolved effective limit. 0 = not yet resolved. The resolved
// value is always non-zero, so a benign race under free-threading just has
// multiple threads compute the same value.
var max_depth_cache: std.atomic.Value(u32) = std.atomic.Value(u32).init(0);

fn maxDepth() u32 {
    const cached = max_depth_cache.load(.monotonic);
    if (cached != 0) return cached;

    var result: u32 = default_max_depth;
    if (std.c.getenv("HYPER_JSON_MAX_DEPTH")) |env_ptr| {
        const env_val = std.mem.sliceTo(env_ptr, 0);
        if (std.fmt.parseInt(u32, env_val, 10)) |n| {
            if (n > 0) result = @min(n, max_depth_ceiling);
        } else |_| {}
    }
    max_depth_cache.store(result, .monotonic);
    return result;
}

/// Re-resolve the depth limit and report it, for the server's one
/// single-threaded configuration pass and the snapshot it publishes. The
/// parser is reachable without a server (fast_json_loads), so the limit stays
/// lazily resolved for that path; a server start drops the cached value first
/// so the limit belongs to the settings this server was started with.
pub fn resolveMaxDepth() u32 {
    max_depth_cache.store(0, .monotonic);
    return maxDepth();
}

/// Set the parse error and say nothing else. One message site for the whole
/// parser, and noinline like `py.setValueError` itself, so a report written in
/// the value loop costs the loop a call instruction rather than a kilobyte of
/// formatter stack on every document — including the overwhelming majority that
/// never fail.
noinline fn refuse(comptime fmt: []const u8, args: anytype) void {
    py.setValueError(fmt, args);
}

/// Parse a JSON DOCUMENT and return a Python object (dict, list, str, int,
/// float, bool, None). Returns null on parse error (sets Python exception).
///
/// A document is ONE value and nothing else. Bytes after that value — which a
/// client chooses freely — used to be ignored, so `[1,2] xyz` parsed here as
/// `[1, 2]` while every reader using json.loads refused the same bytes; one
/// body then meant two things to two components. The check is a single compare
/// after the value, over a tail that is empty in every well-formed document.
pub fn jsonToPython(json: []const u8) ?*c.PyObject {
    var pos: usize = 0;
    const value = parseValue(json, &pos) orelse return null;
    if (pos == json.len) return value; // the common document ends where its value does
    const after = simd.skipWhitespaceSIMD(json, pos);
    if (after != json.len) {
        c.Py_DecRef(value);
        refuse(
            "JSON: unexpected data at position {d} (expected end of document after the top-level value)",
            .{after},
        );
        return null;
    }
    return value;
}

// ── Iterative value parser (SIMD-accelerated) ────────────────────────────────
//
// An in-progress container: a Python list (array) or a Python dict (object)
// being built. For objects, `pending_key` holds the parsed key awaiting its
// value (an owned reference).
const Frame = struct {
    container: *c.PyObject,
    is_object: bool,
    pending_key: ?*c.PyObject,
};

// Explicit nesting stack. Small documents (nesting ≤ inline_cap) never touch the
// heap — the common shallow case stays allocation-free, matching or beating the
// old recursive parser. Deeper nesting spills to a heap slice that grows by
// doubling, so depth is bounded by heap, not by the native call stack.
const FrameStack = struct {
    inline_buf: [inline_cap]Frame = undefined,
    heap: ?[]Frame = null,
    len: usize = 0,

    const inline_cap = 32;

    fn active(self: *FrameStack) []Frame {
        return if (self.heap) |h| h else self.inline_buf[0..];
    }

    fn push(self: *FrameStack, f: Frame) bool {
        const cap = if (self.heap) |h| h.len else inline_cap;
        if (self.len == cap) {
            const new_heap = allocator.alloc(Frame, cap * 2) catch return false;
            @memcpy(new_heap[0..self.len], self.active()[0..self.len]);
            if (self.heap) |old| allocator.free(old);
            self.heap = new_heap;
        }
        self.active()[self.len] = f;
        self.len += 1;
        return true;
    }

    fn top(self: *FrameStack) *Frame {
        return &self.active()[self.len - 1];
    }

    fn pop(self: *FrameStack) void {
        self.len -= 1;
    }

    fn deinit(self: *FrameStack) void {
        if (self.heap) |h| allocator.free(h);
    }

    // Release every still-live container + pending key. Called on the error path
    // so a mid-parse failure never leaks the partially-built object graph.
    fn releaseAll(self: *FrameStack) void {
        for (self.active()[0..self.len]) |f| {
            c.Py_DecRef(f.container);
            if (f.pending_key) |k| c.Py_DecRef(k);
        }
    }
};

/// Parse a single JSON value at the given position, advancing pos past it.
/// Public so model_validator can use it for single-pass JSON → model. The parse
/// is iterative (no self-recursion), so arbitrarily-nested input is bounded by
/// the depth policy (maxDepth) and never by the native stack — an over-deep
/// document yields a normal parse error, not a crash.
pub fn parseValue(json: []const u8, pos: *usize) ?*c.PyObject {
    // Scalar fast path: a value that is not a container needs no nesting stack.
    // Covers JSONB scalar cells (numbers, strings, bools, null) with zero
    // stack setup — as cheap as the old direct-dispatch path.
    pos.* = simd.skipWhitespaceSIMD(json, pos.*);
    if (pos.* >= json.len) {
        refuse("JSON: unexpected end of input at position {d} (expected a value)", .{pos.*});
        return null;
    }
    switch (json[pos.*]) {
        '{', '[' => {}, // containers fall through to the iterative parser
        '"' => return parseString(json, pos),
        't' => return parseTrue(json, pos),
        'f' => return parseFalse(json, pos),
        'n' => return parseNull(json, pos),
        'N' => return parseNaN(json, pos),
        'I' => return parseInfinity(json, pos, false),
        '-', '0'...'9' => return parseNumber(json, pos),
        else => {
            refuse("JSON: unexpected character at position {d} (expected a value)", .{pos.*});
            return null;
        },
    }

    var stack: FrameStack = .{};
    defer stack.deinit();

    return parseValueImpl(json, pos, &stack) catch {
        stack.releaseAll();
        // Every throw site sets a Python exception; guarantee one regardless.
        if (c.PyErr_Occurred() == null) refuse("JSON: parse error", .{});
        return null;
    };
}

const ParseError = error{ Parse, OutOfMemory };

fn parseValueImpl(json: []const u8, pos: *usize, stack: *FrameStack) ParseError!*c.PyObject {
    const limit = maxDepth();

    outer: while (true) {
        // ── Read one value into the current context ──────────────────────────
        pos.* = simd.skipWhitespaceSIMD(json, pos.*);
        if (pos.* >= json.len) {
            refuse("JSON: unexpected end of input at position {d} (expected a value)", .{pos.*});
            return error.Parse;
        }

        var val: *c.PyObject = switch (json[pos.*]) {
            '{' => blk: {
                // DoS policy: bound how deep the resulting Python object graph goes.
                if (stack.len >= limit) {
                    refuse("JSON: maximum nesting depth ({d}) exceeded at position {d}", .{ limit, pos.* });
                    return error.Parse;
                }
                pos.* += 1; // skip '{'
                const dict = py.newDict() orelse return error.Parse;
                const after = simd.skipWhitespaceSIMD(json, pos.*);
                if (after < json.len and json[after] == '}') {
                    pos.* = after + 1; // empty object — a complete value
                    break :blk dict;
                }
                if (!stack.push(.{ .container = dict, .is_object = true, .pending_key = null })) {
                    c.Py_DecRef(dict);
                    return error.OutOfMemory;
                }
                try readObjectKey(json, pos, stack); // sets pending_key on the new top
                continue :outer; // now read this key's value
            },
            '[' => blk: {
                if (stack.len >= limit) {
                    refuse("JSON: maximum nesting depth ({d}) exceeded at position {d}", .{ limit, pos.* });
                    return error.Parse;
                }
                pos.* += 1; // skip '['
                const list = c.PyList_New(0) orelse return error.Parse;
                const after = simd.skipWhitespaceSIMD(json, pos.*);
                if (after < json.len and json[after] == ']') {
                    pos.* = after + 1; // empty array — a complete value
                    break :blk list;
                }
                if (!stack.push(.{ .container = list, .is_object = false, .pending_key = null })) {
                    c.Py_DecRef(list);
                    return error.OutOfMemory;
                }
                continue :outer; // read the first element as a value
            },
            '"' => parseString(json, pos) orelse return error.Parse,
            't' => parseTrue(json, pos) orelse return error.Parse,
            'f' => parseFalse(json, pos) orelse return error.Parse,
            'n' => parseNull(json, pos) orelse return error.Parse,
            'N' => parseNaN(json, pos) orelse return error.Parse,
            'I' => parseInfinity(json, pos, false) orelse return error.Parse,
            '-', '0'...'9' => parseNumber(json, pos) orelse return error.Parse,
            else => {
                refuse("JSON: unexpected character at position {d} (expected a value)", .{pos.*});
                return error.Parse;
            },
        };

        // ── Attach the completed value, then settle separators, popping any
        //    containers that just closed (their completed value bubbles up). ──
        while (true) {
            if (stack.len == 0) return val; // root value complete

            const frame = stack.top();
            if (frame.is_object) {
                const key = frame.pending_key.?;
                // PyDict_SetItem does NOT steal refs.
                if (c.PyDict_SetItem(frame.container, key, val) != 0) {
                    c.Py_DecRef(val);
                    return error.Parse;
                }
                c.Py_DecRef(key);
                frame.pending_key = null;
                c.Py_DecRef(val);
            } else {
                if (c.PyList_Append(frame.container, val) != 0) {
                    c.Py_DecRef(val);
                    return error.Parse;
                }
                c.Py_DecRef(val);
            }
            // val is now owned by the container; do not touch it again.

            pos.* = simd.skipWhitespaceSIMD(json, pos.*);
            if (pos.* >= json.len) {
                refuse(
                    "JSON: unterminated container at position {d} (expected ',' or a closing bracket)",
                    .{pos.*},
                );
                return error.Parse;
            }
            const sep = json[pos.*];
            const close: u8 = if (frame.is_object) '}' else ']';
            if (sep == ',') {
                pos.* += 1;
                if (frame.is_object) try readObjectKey(json, pos, stack);
                continue :outer; // read the next value
            } else if (sep == close) {
                pos.* += 1;
                val = frame.container; // completed container bubbles up
                stack.pop();
                continue; // settle it into the parent (or return as root)
            } else {
                refuse(
                    "JSON: unexpected character at position {d} (expected ',' or '{c}' in container)",
                    .{ pos.*, close },
                );
                return error.Parse;
            }
        }
    }
}

// Read an object key + ':' at the current position and store the key as the top
// frame's pending value key. Advances pos past the colon.
fn readObjectKey(json: []const u8, pos: *usize, stack: *FrameStack) ParseError!void {
    pos.* = simd.skipWhitespaceSIMD(json, pos.*);
    if (pos.* >= json.len or json[pos.*] != '"') {
        refuse("JSON: unexpected character at position {d} (expected a string key)", .{pos.*});
        return error.Parse;
    }
    const key = parseString(json, pos) orelse return error.Parse;
    pos.* = simd.skipWhitespaceSIMD(json, pos.*);
    if (pos.* >= json.len or json[pos.*] != ':') {
        c.Py_DecRef(key);
        refuse("JSON: unexpected character at position {d} (expected ':' after the key)", .{pos.*});
        return error.Parse;
    }
    pos.* += 1; // skip ':'
    stack.top().pending_key = key;
}

/// Report a string the scanner refused. Noinline on purpose: the formatting
/// code is several times the size of the scan, and leaving it inline in
/// parseString grows the loop that reads every value in the document.
noinline fn stringScanError(json: []const u8, contents_at: usize, control: bool) void {
    if (!control) {
        refuse(
            "JSON: unterminated string starting at position {d} (expected a closing '\"')",
            .{contents_at - 1},
        );
        return;
    }
    // Walk to the offending byte so the message names it. The scan itself
    // stays free of position bookkeeping.
    var at = contents_at;
    while (at < json.len and json[at] >= 0x20) at += 1;
    refuse(
        "JSON: unescaped control character 0x{X:0>2} in string at position {d} (expected an escape sequence)",
        .{ if (at < json.len) json[at] else @as(u8, 0), at },
    );
}

/// Report a refused escape sequence. Noinline for the same reason.
noinline fn escapeError(at: usize, expected: []const u8) void {
    refuse("JSON: invalid escape at position {d} (expected {s})", .{ at, expected });
}

fn parseString(json: []const u8, pos: *usize) ?*c.PyObject {
    pos.* += 1; // skip opening '"'
    const contents_at = pos.*;

    // SIMD string extraction: 32-byte blocks scanning for the quote, the
    // backslash, and the control characters a string may not carry unescaped.
    const result = simd.extractString(json, contents_at) catch |err| {
        stringScanError(json, contents_at, err == error.ControlCharacterInString);
        return null;
    };

    pos.* = result.end;

    if (!result.has_escapes) {
        // Fast path: zero-copy, no escapes — direct to Python string
        return py.newString(result.slice);
    }

    // Slow path: has escape sequences — use simd_json_parser's processEscapes
    const outcome = simd.processEscapes(result.slice, allocator) catch {
        refuse("JSON: out of memory decoding the string at position {d}", .{contents_at});
        return null;
    };
    switch (outcome) {
        .invalid => |refused| {
            escapeError(contents_at + refused.offset, refused.expected);
            return null;
        },
        .ok => |decoded| {
            defer allocator.free(decoded.text);
            // An unpaired surrogate is kept as its code point, exactly as
            // json.loads keeps it, which the strict decoder cannot express.
            if (decoded.has_lone_surrogate) return py.newStrSurrogatePass(decoded.text);
            return py.newString(decoded.text);
        },
    }
}

/// One shape for every number refusal: where it is and what belonged there.
/// Noinline: it is only ever reached when a document is already refused, and
/// its formatting code has no business inside the number scanner's caller.
noinline fn numberError(at: usize, expected: []const u8) ?*c.PyObject {
    refuse("JSON: invalid number at position {d} (expected {s})", .{ at, expected });
    return null;
}

fn parseNumber(json: []const u8, pos: *usize) ?*c.PyObject {
    const start = pos.*;

    // A leading '-' can begin -Infinity as well as a number. Both dispatch
    // sites route '-' here, so the negative case belongs here too.
    if (start + 1 < json.len and json[start + 1] == 'I') {
        pos.* += 1;
        return parseInfinity(json, pos, true);
    }

    // Check if this is a float by scanning ahead
    var i = start;
    if (i < json.len and json[i] == '-') i += 1;
    while (i < json.len and json[i] >= '0' and json[i] <= '9') i += 1;
    const is_float = i < json.len and (json[i] == '.' or json[i] == 'e' or json[i] == 'E');

    if (!is_float) {
        // SIMD integer parsing: 8-digit SIMD parallel digit processing.
        // Only an OVERFLOW may fall through to Python's arbitrary precision:
        // a catch-all here handed `0123` to a second, laxer scanner and
        // produced 123 for bytes json.loads refuses.
        const int_result = simd.parseInteger(json, start) catch |err| switch (err) {
            error.IntegerOverflow => return parseNumberFallback(json, pos),
            error.LeadingZeroInNumber => return numberError(start, "no further digit after a leading '0'"),
            else => return numberError(start, "a digit"),
        };
        pos.* = int_result.end;
        return py.newInt(int_result.value);
    }

    // Float parsing with SIMD boundary detection
    const float_result = simd.parseFloat(json, start) catch |err| switch (err) {
        error.LeadingZeroInNumber => return numberError(start, "no further digit after a leading '0'"),
        else => return numberError(start, "a number"),
    };
    pos.* = float_result.end;
    return c.PyFloat_FromDouble(float_result.value);
}

/// Fallback for numbers too large for i64 — use Python's arbitrary precision
fn parseNumberFallback(json: []const u8, pos: *usize) ?*c.PyObject {
    const start = pos.*;
    if (pos.* < json.len and json[pos.*] == '-') pos.* += 1;
    while (pos.* < json.len and json[pos.*] >= '0' and json[pos.*] <= '9') pos.* += 1;
    if (pos.* < json.len and json[pos.*] == '.') {
        pos.* += 1;
        while (pos.* < json.len and json[pos.*] >= '0' and json[pos.*] <= '9') pos.* += 1;
    }
    if (pos.* < json.len and (json[pos.*] == 'e' or json[pos.*] == 'E')) {
        pos.* += 1;
        if (pos.* < json.len and (json[pos.*] == '+' or json[pos.*] == '-')) pos.* += 1;
        while (pos.* < json.len and json[pos.*] >= '0' and json[pos.*] <= '9') pos.* += 1;
    }
    const num_str = json[start..pos.*];
    if (num_str.len == 0) {
        return numberError(start, "a digit");
    }
    // Use Python's parser for arbitrary precision
    const py_str = py.newString(num_str) orelse return null;
    defer c.Py_DecRef(py_str);
    // Try int first, then float
    if (std.mem.findAny(u8, num_str, ".eE")) |_| {
        return c.PyFloat_FromString(py_str);
    }
    // Need null-terminated string for PyLong_FromString
    // bounded: the stack path is taken only when the number is shorter than this buffer (the
    // test is on the next line); a longer one goes to the heap allocation below, sized from the
    // number itself.
    var buf: [128]u8 = undefined;
    if (num_str.len < buf.len) {
        @memcpy(buf[0..num_str.len], num_str);
        buf[num_str.len] = 0;
        return c.PyLong_FromString(&buf, null, 10);
    }
    const heap = allocator.alloc(u8, num_str.len + 1) catch return null;
    defer allocator.free(heap);
    @memcpy(heap[0..num_str.len], num_str);
    heap[num_str.len] = 0;
    return c.PyLong_FromString(heap.ptr, null, 10);
}

fn parseTrue(json: []const u8, pos: *usize) ?*c.PyObject {
    if (pos.* + 4 <= json.len and std.mem.eql(u8, json[pos.* .. pos.* + 4], "true")) {
        pos.* += 4;
        return py.pyTrue();
    }
    refuse("JSON: invalid literal at position {d} (expected 'true')", .{pos.*});
    return null;
}

fn parseFalse(json: []const u8, pos: *usize) ?*c.PyObject {
    if (pos.* + 5 <= json.len and std.mem.eql(u8, json[pos.* .. pos.* + 5], "false")) {
        pos.* += 5;
        return py.pyFalse();
    }
    refuse("JSON: invalid literal at position {d} (expected 'false')", .{pos.*});
    return null;
}

/// `NaN`, `Infinity` and `-Infinity` are what json.dumps writes for the
/// non-finite floats (allow_nan is its default) and what json.loads reads back.
/// Without these the platform's own serializer produced documents its own
/// parser rejected.
fn parseNaN(json: []const u8, pos: *usize) ?*c.PyObject {
    if (pos.* + 3 <= json.len and std.mem.eql(u8, json[pos.* .. pos.* + 3], "NaN")) {
        pos.* += 3;
        return c.PyFloat_FromDouble(std.math.nan(f64));
    }
    refuse("JSON: invalid literal at position {d} (expected 'NaN')", .{pos.*});
    return null;
}

fn parseInfinity(json: []const u8, pos: *usize, negative: bool) ?*c.PyObject {
    if (pos.* + 8 <= json.len and std.mem.eql(u8, json[pos.* .. pos.* + 8], "Infinity")) {
        pos.* += 8;
        return c.PyFloat_FromDouble(if (negative) -std.math.inf(f64) else std.math.inf(f64));
    }
    refuse("JSON: invalid literal at position {d} (expected 'Infinity')", .{pos.*});
    return null;
}

fn parseNull(json: []const u8, pos: *usize) ?*c.PyObject {
    if (pos.* + 4 <= json.len and std.mem.eql(u8, json[pos.* .. pos.* + 4], "null")) {
        pos.* += 4;
        return py.pyNone();
    }
    refuse("JSON: invalid literal at position {d} (expected 'null')", .{pos.*});
    return null;
}

// ── Exported C function for Python ───────────────────────────────────────────

/// Python-callable: json_loads_native(json_str) → Python object
/// SIMD-accelerated JSON parsing directly into Python dict/list/str/int/float/bool/None.
pub fn json_loads_native(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var json_ptr: [*c]const u8 = null;
    var json_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#", &json_ptr, &json_len) == 0) return null;

    if (json_len <= 0) {
        refuse("JSON: empty input at position 0 (expected a value)", .{});
        return null;
    }

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const json: []const u8 = json_ptr[0..@intCast(json_len)];
    return jsonToPython(json);
}

// ── Tests ────────────────────────────────────────────────────────────────────

const testing = std.testing;

fn ensurePython() void {
    if (c.Py_IsInitialized() == 0) c.Py_Initialize();
}

test "depth policy: over-deep array nesting errors instead of crashing" {
    ensurePython();
    const limit = maxDepth();

    // `[` * N + `]` * N with N well beyond the limit. The iterative parser must
    // return a clean error (null + Python exception set), never a crash — and
    // must NOT have built a limit-deep Python object graph before erroring.
    const n: usize = @as(usize, limit) + 50;
    const buf = try testing.allocator.alloc(u8, n * 2);
    defer testing.allocator.free(buf);
    @memset(buf[0..n], '[');
    @memset(buf[n..], ']');

    var pos: usize = 0;
    const result = parseValue(buf, &pos);
    try testing.expect(result == null);
    try testing.expect(c.PyErr_Occurred() != null);
    c.PyErr_Clear();
}

test "depth policy: over-deep object nesting errors instead of crashing" {
    ensurePython();
    const limit = maxDepth();

    // `{"a":` * N + `}` * N — the object path must count depth too.
    const n: usize = @as(usize, limit) + 50;
    const open = "{\"a\":";
    const buf = try testing.allocator.alloc(u8, n * open.len + n);
    defer testing.allocator.free(buf);
    var i: usize = 0;
    while (i < n) : (i += 1) @memcpy(buf[i * open.len ..][0..open.len], open);
    @memset(buf[n * open.len ..], '}');

    var pos: usize = 0;
    const result = parseValue(buf, &pos);
    try testing.expect(result == null);
    try testing.expect(c.PyErr_Occurred() != null);
    c.PyErr_Clear();
}

test "iterative parser: extreme nesting is heap-bounded, not a stack crash" {
    ensurePython();

    // 100k-deep array — the value that SIGSEGV'd the recursive parser. The
    // iterative parser tracks nesting on the heap, so this must be an ordinary
    // parse error (depth policy), never a native stack overflow.
    const n: usize = 100_000;
    const buf = try testing.allocator.alloc(u8, n * 2);
    defer testing.allocator.free(buf);
    @memset(buf[0..n], '[');
    @memset(buf[n..], ']');

    var pos: usize = 0;
    const result = parseValue(buf, &pos);
    try testing.expect(result == null);
    try testing.expect(c.PyErr_Occurred() != null);
    c.PyErr_Clear();
}

test "depth policy: legitimately deep-but-under-limit nesting parses correctly" {
    ensurePython();

    // 500 levels of array nesting, innermost value 42:  [[[…[42]…]]]
    // Well under the default limit — must parse to the correct nested structure.
    const depth: usize = 500;
    const buf = try testing.allocator.alloc(u8, depth * 2 + 2);
    defer testing.allocator.free(buf);
    @memset(buf[0..depth], '[');
    buf[depth] = '4';
    buf[depth + 1] = '2';
    @memset(buf[depth + 2 ..], ']');

    var pos: usize = 0;
    const result = parseValue(buf, &pos);
    try testing.expect(result != null);
    const root = result.?;
    defer c.Py_DecRef(root);

    // Walk down all 500 levels and confirm the innermost scalar is 42.
    var cur = root;
    var d: usize = 0;
    while (d < depth) : (d += 1) {
        try testing.expect(c.PyList_Check(cur) != 0);
        try testing.expect(c.PyList_Size(cur) == 1);
        cur = c.PyList_GetItem(cur, 0).?; // borrowed
    }
    try testing.expect(c.PyLong_AsLong(cur) == 42);
}

/// `d[key]`, borrowed, for the tests below: the key built by value rather than
/// by the interning C-string form.
fn testItem(d: *c.PyObject, key: [*:0]const u8) ?*c.PyObject {
    const k = c.PyUnicode_FromString(key) orelse return null;
    defer c.Py_DecRef(k);
    // local: a test helper reading a dict the test itself just parsed.
    return c.PyDict_GetItem(d, k);
}

test "iterative parser: shallow payload materializes the correct structure" {
    ensurePython();
    var pos: usize = 0;
    const result = parseValue("{\"a\": [1, 2, {\"b\": true}], \"c\": null}", &pos);
    try testing.expect(result != null);
    const obj = result.?;
    defer c.Py_DecRef(obj);

    try testing.expect(c.PyDict_Check(obj) != 0);
    // obj["a"] is a 3-element list
    const a = testItem(obj, "a").?; // borrowed
    try testing.expect(c.PyList_Check(a) != 0);
    try testing.expect(c.PyList_Size(a) == 3);
    // a[2]["b"] is True
    const inner = c.PyList_GetItem(a, 2).?; // borrowed
    try testing.expect(c.PyDict_Check(inner) != 0);
    const b = testItem(inner, "b").?; // borrowed
    try testing.expect(c.PyObject_IsTrue(b) == 1);
    // obj["c"] is None
    const cval = testItem(obj, "c").?; // borrowed
    try testing.expect(cval == py.pyNone());
}
