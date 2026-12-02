// Thin wrappers around the Python C-API.
// Everything the rest of the Zig codebase needs goes through here.

// The CPython headers, translated to Zig at build time: src/python_api.h
// through the vendored translate-c package (build.zig, module `python_c`).
pub const c = @import("python_c");

// Re-export the types we use everywhere
pub const PyObject = c.PyObject;
pub const PyMethodDef = c.PyMethodDef;
pub const PyModuleDef = c.PyModuleDef;
pub const PyModuleDef_Base = c.PyModuleDef_Base;
pub const Py_ssize_t = c.Py_ssize_t;

// ── Constants ──
pub const METH_VARARGS = c.METH_VARARGS;
pub const METH_KEYWORDS = c.METH_VARARGS | c.METH_KEYWORDS;
pub const METH_NOARGS = c.METH_NOARGS;

// ── Helpers ──

pub fn incref(obj: *PyObject) *PyObject {
    c.Py_IncRef(obj);
    return obj;
}

pub fn decref(obj: *PyObject) void {
    c.Py_DecRef(obj);
}

pub fn pyNone() *PyObject {
    return incref(&c._Py_NoneStruct);
}

pub fn pyTrue() *PyObject {
    return incref(@ptrCast(&c._Py_TrueStruct));
}

pub fn pyFalse() *PyObject {
    return incref(@ptrCast(&c._Py_FalseStruct));
}

pub fn isNone(obj: *PyObject) bool {
    return obj == @as(*PyObject, @ptrCast(&c._Py_NoneStruct));
}

/// `type(o).__name__` as a C string, for an error message that has to name a
/// type the way the Python code beside it does. `tp_name` carries the module
/// for a static C type (`decimal.Decimal`, `datetime.datetime`); `__name__` is
/// its last dotted component, which is a suffix of that NUL-terminated string,
/// so no copy is made.
pub fn typeShortNameZ(o: *PyObject) [*:0]const u8 {
    const full: [*:0]const u8 = c.Py_TYPE(o).*.tp_name;
    const name = std.mem.sliceTo(full, 0);
    if (std.mem.findScalarLast(u8, name, '.')) |dot| return full + dot + 1;
    return full;
}

/// `typeShortNameZ` as a slice.
pub fn typeShortName(o: *PyObject) []const u8 {
    return std.mem.sliceTo(typeShortNameZ(o), 0);
}

/// `None` WITHOUT taking a reference, for the C-API calls that take one of
/// their own — `PyTuple_Pack`, `PyDict_SetItem` and their kin. The reference
/// `pyNone` adds is free, None being immortal, but it is a reference the caller
/// then owns; at these sites giving it back is a decref written out for nothing.
pub fn noneBorrowed() *PyObject {
    return @ptrCast(&c._Py_NoneStruct);
}

/// THE bounds rule for every buffer this extension writes from outside the
/// process, stated in full in `bounds.zig`: sized from the input with an
/// explicit ceiling above which the call is REFUSED, or grown, or a fixed stack
/// buffer whose bound is provable from a constant enforced upstream and which
/// says so. Re-exported here because every module already imports `py`, so the
/// rule and the two helpers that implement it — `bounds.Builder`, which refuses
/// instead of truncating, and `bounds.castSize`, which fails instead of
/// wrapping — are one name away from every buffer they govern.
pub const bounds = @import("bounds.zig");
const pynames = @import("names.zig");

/// The most bytes of any ONE text argument an exception message quotes.
///
/// A message is formatted from a comptime format string and arguments, and
/// the text arguments — a template path, a route pattern, a header name, a
/// Python type name — came from outside this process at any length. The old
/// shape formatted into a fixed 1024-byte buffer and, when a long argument did
/// not fit, raised the bare words "internal error": the one message that says
/// nothing at all replaced the one that named the problem, exactly when the
/// input was unusual enough to deserve it. Now every text argument is quoted
/// by at most this many bytes (cut on a UTF-8 boundary, marked with `...`)
/// and the buffer is sized at compile time from the format string and the
/// argument TYPES, so a message fits by construction and the sentence around
/// the argument — the part that says what went wrong — is never lost.
pub const MESSAGE_TEXT_MAX: usize = 256;

/// `setDbError` quotes server text (a message, a DETAIL, an SQL excerpt) and
/// keeps as much of it as it always could.
pub const DB_MESSAGE_TEXT_MAX: usize = 1024;

/// What a clipped text argument ends with, so a reader can tell a quoted
/// prefix from the whole value.
const CLIP_MARK = "...";

/// Room each argument's format specifier may add past the value itself — a
/// width, a fill, a sign.
const SPEC_SLACK: usize = 64;

const TextKind = enum { none, text, optional_text };

/// Is `T` a byte string the formatter prints with `{s}`: a slice of `u8`, a
/// pointer to an array of `u8` (a string literal), or a NUL-terminated
/// many-pointer?
fn isByteText(comptime T: type) bool {
    return switch (@typeInfo(T)) {
        .pointer => |p| switch (p.size) {
            .slice => p.child == u8,
            .one => switch (@typeInfo(p.child)) {
                .array => |a| a.child == u8,
                else => false,
            },
            .many => p.child == u8 and p.sentinel() != null,
            .c => false,
        },
        else => false,
    };
}

fn textKind(comptime T: type) TextKind {
    if (isByteText(T)) return .text;
    return switch (@typeInfo(T)) {
        .optional => |o| if (isByteText(o.child)) .optional_text else .none,
        else => .none,
    };
}

/// The argument tuple a message is formatted from once every text argument is
/// a clipped `[]const u8` and every comptime number a runtime one.
fn ClippedArgs(comptime Args: type) type {
    const field_types = @typeInfo(Args).@"struct".field_types;
    var types: [field_types.len]type = undefined;
    for (field_types, 0..) |field_type, i| {
        types[i] = switch (textKind(field_type)) {
            .text => []const u8,
            .optional_text => ?[]const u8,
            .none => switch (@typeInfo(field_type)) {
                .comptime_int => i128,
                .comptime_float => f64,
                else => field_type,
            },
        };
    }
    return @Tuple(&types);
}

fn textFieldCount(comptime Args: type) usize {
    var n: usize = 0;
    for (@typeInfo(Args).@"struct".field_types) |field_type| {
        if (textKind(field_type) != .none) n += 1;
    }
    return n;
}

/// The most bytes one argument of type `T` can print as, before `SPEC_SLACK`.
/// A type with no such bound is a compile error naming it: a message whose
/// size cannot be known is the defect this sizing exists to remove.
fn argBound(comptime T: type, comptime text_max: usize) usize {
    return switch (textKind(T)) {
        // Doubled: `{x}` prints a byte string as two hex digits per byte.
        .text, .optional_text => 2 * (text_max + CLIP_MARK.len),
        .none => switch (@typeInfo(T)) {
            // `{b}` of a u128 is 128 digits.
            .int, .comptime_int => 130,
            // `{d}` of the largest f64 is 309 integer digits.
            .float, .comptime_float => 400,
            .bool => 5,
            .optional => |o| argBound(o.child, text_max) + 4,
            .@"enum" => |e| blk: {
                var widest: usize = 0;
                for (e.field_names) |name| widest = @max(widest, name.len);
                break :blk @typeName(T).len + widest + 40;
            },
            .error_set => |es| blk: {
                const names = es.error_names orelse break :blk 256;
                var widest: usize = 0;
                for (names) |name| widest = @max(widest, name.len);
                break :blk @typeName(T).len + widest + 8;
            },
            else => @compileError("an exception message cannot bound an argument of type " ++ @typeName(T)),
        },
    };
}

/// The bytes a message of this format and these argument types can need.
fn messageBound(comptime fmt: []const u8, comptime Args: type, comptime text_max: usize) usize {
    var n: usize = fmt.len;
    for (@typeInfo(Args).@"struct".field_types) |field_type| n += argBound(field_type, text_max) + SPEC_SLACK;
    return n;
}

fn textBytes(v: anytype) []const u8 {
    return switch (@typeInfo(@TypeOf(v)).pointer.size) {
        .many => std.mem.span(v),
        else => v,
    };
}

/// `bytes`, or its first `text_max` bytes cut on a UTF-8 boundary with
/// `CLIP_MARK` after them, copied into `scratch`.
fn clipText(comptime text_max: usize, bytes: []const u8, scratch: *[text_max + CLIP_MARK.len]u8) []const u8 {
    if (bytes.len <= text_max) return bytes;
    var cut = text_max;
    while (cut > 0 and (bytes[cut] & 0xC0) == 0x80) cut -= 1;
    @memcpy(scratch[0..cut], bytes[0..cut]);
    @memcpy(scratch[cut..][0..CLIP_MARK.len], CLIP_MARK);
    return scratch[0 .. cut + CLIP_MARK.len];
}

/// `fmt` formatted from `args` into `buf`, every text argument clipped to
/// `text_max` bytes. `buf` is sized by `messageBound`, so the message fits.
fn formatClipped(
    comptime text_max: usize,
    comptime fmt: []const u8,
    args: anytype,
    buf: *[messageBound(fmt, @TypeOf(args), text_max)]u8,
) []const u8 {
    const Args = @TypeOf(args);
    var scratch: [textFieldCount(Args)][text_max + CLIP_MARK.len]u8 = undefined;
    var clipped: ClippedArgs(Args) = undefined;
    comptime var t: usize = 0;
    const info = @typeInfo(Args).@"struct";
    inline for (info.field_names, info.field_types, 0..) |name, field_type, i| {
        switch (comptime textKind(field_type)) {
            .text => {
                clipped[i] = clipText(text_max, textBytes(@field(args, name)), &scratch[t]);
                t += 1;
            },
            .optional_text => {
                clipped[i] = if (@field(args, name)) |v| clipText(text_max, textBytes(v), &scratch[t]) else null;
                t += 1;
            },
            .none => clipped[i] = @field(args, name),
        }
    }
    // bounded: `buf` is sized at compile time from the format string and the
    // argument types, and every text argument was clipped above, so this
    // cannot run out of room; a format that prints one argument twice past the
    // specifier slack still raises a sentence naming the format.
    return std.mem.print(buf, fmt, clipped) catch "error message exceeded its computed bound: " ++ fmt;
}

/// Raise `exc` with `fmt` formatted from `args` (see `formatClipped`). The
/// message crosses as UTF-8 with replacement, so a quoted argument that is not
/// valid UTF-8 (a path from a byte string, a cut excerpt) still raises THIS
/// error rather than a UnicodeDecodeError that has lost it.
fn raiseFormatted(exc: *PyObject, comptime text_max: usize, comptime fmt: []const u8, args: anytype) void {
    // bounded: sized at compile time by `messageBound` for exactly this format
    // and these argument types.
    var buf: [messageBound(fmt, @TypeOf(args), text_max)]u8 = undefined;
    const msg = formatClipped(text_max, fmt, args, &buf);
    const text = strReplace(msg) orelse return;
    defer c.Py_DecRef(text);
    c.PyErr_SetObject(exc, text);
}

/// NOINLINE, and so are `setValueError` and `setTypeError` below. Each of these
/// is generic over its format string, so before this the compiler expanded the
/// formatter — and its kilobyte of stack — into every one of the several hundred
/// call sites in this extension. Dozens of those sit inside per-item loops (the
/// metric registry's key walk, the h3 argument ladders, the WebSocket frame
/// path, the row loops in `db.zig`), where the enlarged frame and its prologue
/// were paid by every item that did NOT fail. Raising an exception ends the
/// call; one call instruction is all it can be worth, so the refusal is a call
/// rather than an expansion and the hot loop keeps its small frame.
pub noinline fn setError(comptime fmt: []const u8, args: anytype) void {
    raiseFormatted(c.PyExc_RuntimeError, MESSAGE_TEXT_MAX, fmt, args);
}

/// Raise a Python `ValueError` instead of `RuntimeError`. Use for
/// input-validation failures so callers can write idiomatic
/// `except ValueError:` instead of catching RuntimeError.
pub noinline fn setValueError(comptime fmt: []const u8, args: anytype) void {
    raiseFormatted(c.PyExc_ValueError, MESSAGE_TEXT_MAX, fmt, args);
}

/// Raise a Python `MemoryError` naming what could not be allocated. For a
/// native allocation that failed: the caller's work is abandoned, never
/// finished with a piece missing. The message is built on the stack; if even
/// the Python string for it cannot be made, that failure's own MemoryError is
/// what the caller sees.
pub noinline fn setMemoryError(comptime fmt: []const u8, args: anytype) void {
    raiseFormatted(c.PyExc_MemoryError, MESSAGE_TEXT_MAX, fmt, args);
}

/// The exception type every database failure is raised as:
/// `_hyperdjango_native.DbError`, a `RuntimeError` subclass whose instances
/// carry `sqlstate` (the five-character SQLSTATE, `str`), `constraint_name`
/// (the constraint the server named, `""` when it named none) and
/// `server_message` (the server's own message, or the driver's explanation,
/// without the driver's prefix and SQL excerpt).
///
/// The Python driver turns it into its typed PEP 249 hierarchy by the CODE, the
/// one part of a PostgreSQL error that is locale-independent and cannot be
/// imitated by the text around it — a server message quotes identifiers,
/// values and `RAISE EXCEPTION` text, so classifying by message words files a
/// division by zero, whose message says none of them, as a bare DatabaseError.
///
/// Created once, by `initDbErrorType` in the module-exec slot, before any
/// entry point can run; read-only afterwards.
pub var db_error_type: ?*PyObject = null;

/// `ConnectRefused`, a `DbError`: PostgreSQL answered a new connection's
/// startup with an ErrorResponse (an unknown database, a failed
/// authentication, too many connections). Its `sqlstate` is the SERVER's
/// code (3D000, 28P01, 28000, 53300, ...), and the Python driver raises it as
/// an OperationalError whatever that code's class -- the connect failed --
/// while a connect no server answered stays a plain `DbError` with the
/// client code 08001. Created beside `DbError`, read-only afterwards.
pub var connect_refused_type: ?*PyObject = null;

/// Create `DbError` and `ConnectRefused` and publish them on the module.
/// Returns 0, or -1 with the exception set.
pub fn initDbErrorType(mod: *PyObject) c_int {
    // module-exec: called only from the module-exec slot, once, before any entry point runs.
    if (db_error_type == null) {
        db_error_type = c.PyErr_NewException("_hyperdjango_native.DbError", c.PyExc_RuntimeError, null) orelse return -1;
    }
    // module-exec: called only from the module-exec slot, once, before any entry point runs.
    if (connect_refused_type == null) {
        connect_refused_type = c.PyErr_NewException("_hyperdjango_native.ConnectRefused", db_error_type.?, null) orelse return -1;
    }
    if (c.PyModule_AddObjectRef(mod, "DbError", db_error_type.?) < 0) return -1;
    return c.PyModule_AddObjectRef(mod, "ConnectRefused", connect_refused_type.?);
}

/// Raise `DbError` carrying `sqlstate` and `constraint`, with a formatted
/// message. NOINLINE for the same reason as `setError`.
///
/// Every string crosses as UTF-8 with replacement: a server message in a
/// non-UTF-8 client encoding, or an SQL excerpt cut inside a character, still
/// raises THIS error with its code rather than a UnicodeDecodeError that has
/// lost it.
pub noinline fn setDbError(sqlstate: []const u8, constraint: []const u8, comptime fmt: []const u8, args: anytype) void {
    setDbErrorWithMessage(sqlstate, constraint, null, fmt, args);
}

/// `setDbError`, with the server's own message (or the driver's explanation
/// for a failure the server never answered) carried apart from the full text
/// as ``server_message`` — what an operator reads, without the driver's
/// prefix and SQL excerpt. Null: the formatted text is that message.
pub noinline fn setDbErrorWithMessage(
    sqlstate: []const u8,
    constraint: []const u8,
    server_message: ?[]const u8,
    comptime fmt: []const u8,
    args: anytype,
) void {
    raiseDbError(db_error_type, sqlstate, constraint, server_message, fmt, args);
}

/// Raise `ConnectRefused` (a `DbError`) carrying the SERVER's `sqlstate`:
/// PostgreSQL refused a new connection's startup. NOINLINE as `setDbError`.
pub noinline fn setConnectRefused(sqlstate: []const u8, comptime fmt: []const u8, args: anytype) void {
    raiseDbError(connect_refused_type, sqlstate, "", null, fmt, args);
}

inline fn raiseDbError(
    error_type: ?*PyObject,
    sqlstate: []const u8,
    constraint: []const u8,
    server_message: ?[]const u8,
    comptime fmt: []const u8,
    args: anytype,
) void {
    // bounded: sized at compile time by `messageBound` for this format and
    // these argument types, with server text quoted up to DB_MESSAGE_TEXT_MAX.
    var buf: [messageBound(fmt, @TypeOf(args), DB_MESSAGE_TEXT_MAX)]u8 = undefined;
    const msg = formatClipped(DB_MESSAGE_TEXT_MAX, fmt, args, &buf);
    const kind = error_type orelse {
        c.PyErr_SetString(c.PyExc_RuntimeError, "internal error: DbError type not initialised");
        return;
    };
    const text = strReplace(msg) orelse return;
    defer c.Py_DecRef(text);
    const exc = c.PyObject_CallOneArg(kind, text) orelse return;
    defer c.Py_DecRef(exc);
    const code = strReplace(sqlstate) orelse return;
    defer c.Py_DecRef(code);
    // By the interned names (`names.zig`): the `*String` setter interns its key
    // per call, under the interpreter's global intern lock.
    if (c.PyObject_SetAttr(exc, pynames.get(.sqlstate), code) < 0) return;
    const named = strReplace(constraint) orelse return;
    defer c.Py_DecRef(named);
    if (c.PyObject_SetAttr(exc, pynames.get(.constraint_name), named) < 0) return;
    // bounded: the server's text clipped to DB_MESSAGE_TEXT_MAX, as in the full message.
    const own = strReplace((server_message orelse msg)[0..@min((server_message orelse msg).len, DB_MESSAGE_TEXT_MAX)]) orelse return;
    defer c.Py_DecRef(own);
    if (c.PyObject_SetAttr(exc, pynames.get(.server_message), own) < 0) return;
    c.PyErr_SetObject(kind, exc);
}

/// A `str` decoded from UTF-8 with replacement, for text whose encoding this
/// side does not control (server messages, cut SQL excerpts).
fn strReplace(s: []const u8) ?*PyObject {
    const n = bounds.castSize(c.Py_ssize_t, s.len) catch {
        c.PyErr_SetString(c.PyExc_OverflowError, "string too long");
        return null;
    };
    return c.PyUnicode_DecodeUTF8(@ptrCast(s.ptr), n, "replace");
}

/// Raise a Python `TypeError`. Use when the caller passed a value of a type
/// this extension has no encoding for — the answer is about the TYPE, not the
/// value, and `except TypeError:` is what a caller writes for it. A type with
/// no encoding is always a refusal naming the type: substituting the value's
/// `str()` writes a Python repr into a database column, which nothing
/// downstream can tell from data.
pub noinline fn setTypeError(comptime fmt: []const u8, args: anytype) void {
    raiseFormatted(c.PyExc_TypeError, MESSAGE_TEXT_MAX, fmt, args);
}

/// Raise a Python `IndexError`. Use when the caller named a position in a
/// fixed table this extension owns — a thread slot, a flag — and the position
/// does not exist. `IndexError` rather than `ValueError` because the caller's
/// mistake is about a subscript and `except IndexError:` is what a caller
/// writes around one. The message carries the ceiling, so the caller learns
/// how big the table actually is instead of bisecting for it.
pub noinline fn setIndexError(comptime fmt: []const u8, args: anytype) void {
    raiseFormatted(c.PyExc_IndexError, MESSAGE_TEXT_MAX, fmt, args);
}

/// THE handle rule, for every registry this extension hands Python a handle to.
///
/// Several subsystems give Python an opaque integer (or capsule) naming a Zig
/// object: the metric registry, the router registry, the hash-ring table, the
/// span ring, the template cache, the pinned-connection table. Each one grew
/// its own answer to a handle that names nothing — one raised `RuntimeError`,
/// one raised it with different wording, two returned `None` and did nothing at
/// all — so what a mistyped handle DOES depended on which group you happened to
/// call into, and two of the six told the caller nothing whatsoever.
///
/// The rule is one sentence: a handle that names nothing in its registry is a
/// `ValueError` naming the group and the handle. A handle whose object has been
/// freed is the same answer — from the caller's side "freed" and "never existed"
/// are the same mistake, and distinguishing them would only be telling a caller
/// which kind of stale handle it kept.
///
/// `ValueError` because a bad handle is bad INPUT, which is the same rule the
/// JSON parser and the router's pattern validation follow; `RuntimeError` is for
/// something going wrong inside the extension. Naming the group matters because
/// a handle is just an integer: `3` is a live router and a dead metric at the
/// same time, and the message is the only thing that says which registry was
/// asked.
///
/// The one documented exception is the span ring's generation check. A span
/// handle whose slot has since been recycled is not a bad handle — it was a
/// good one, and the drain reclaimed its slot — so that stays a silent no-op,
/// with the reason written at the check.
pub fn setInvalidHandle(comptime group: []const u8, handle: anytype) void {
    setValueError(group ++ ": invalid handle {d}", .{handle});
}

/// The same rule for a group whose handle is a capsule rather than an integer:
/// there is no number to name, so the message names the group and says what was
/// expected.
pub fn setInvalidCapsule(comptime group: []const u8) void {
    setValueError(group ++ ": invalid handle (not a live " ++ group ++ ")", .{});
}

pub fn newString(s: []const u8) ?*PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes; there is no allocation this process can hold that is not.
    return c.PyUnicode_FromStringAndSize(@ptrCast(s.ptr), @intCast(s.len));
}

/// Build a Python `str` from a UTF-8 buffer that MAY hold a surrogate code
/// point in its three-byte form. `json.loads` keeps an unpaired `\uD800`
/// escape as that code point rather than dropping or replacing it, so the JSON
/// parser writes the surrogate out in that encoding and decodes the finished
/// buffer here; `newString` (strict UTF-8) would reject it. Only the JSON
/// string path that actually saw an unpaired surrogate takes this call, so the
/// ordinary decode keeps the strict handler. Null with a Python exception set
/// on genuinely malformed UTF-8.
pub fn newStrSurrogatePass(s: []const u8) ?*PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes; there is no allocation this process can hold that is not.
    return c.PyUnicode_DecodeUTF8(@ptrCast(s.ptr), @intCast(s.len), "surrogatepass");
}

/// Build a Python `str` from raw peer bytes LOSSLESSLY via Latin-1. Latin-1 maps
/// every byte 0..=255 to a code point, so this NEVER fails and therefore never
/// leaves a pending exception on a reused per-worker thread state — unlike
/// `newString` (PyUnicode_FromStringAndSize), which raises UnicodeDecodeError on
/// any non-UTF-8 byte and, left uncleared, rides into the NEXT Python call made
/// on that thread. Use at every wire-bytes→str site for header names/values,
/// methods and query strings, matching how the ASGI request path decodes them.
/// Null only on genuine allocation failure.
pub fn newStrLossless(s: []const u8) ?*PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes; there is no allocation this process can hold that is not.
    return c.PyUnicode_DecodeLatin1(@ptrCast(s.ptr), @intCast(s.len), null);
}

/// Decode PATH bytes as UTF-8 with the `surrogateescape` error handler, so a
/// non-ASCII path arrives as text rather than mojibake and an invalid byte maps
/// to a lone surrogate instead of raising. Like `newStrLossless` this NEVER
/// raises and never leaves a pending exception. Null only on allocation failure.
pub fn newStrPathUtf8(s: []const u8) ?*PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes; there is no allocation this process can hold that is not.
    return c.PyUnicode_DecodeUTF8(@ptrCast(s.ptr), @intCast(s.len), "surrogateescape");
}

/// Longest textual IP this module can produce: an IPv4-mapped IPv6 address in
/// full form, "ffff:ffff:ffff:ffff:ffff:ffff:255.255.255.255" (45 bytes).
pub const MAX_IP_TEXT_LEN: usize = 46;

/// Render an IPv4 address (4 bytes, network order) as a dotted quad into `out`.
pub fn formatIpv4(addr: *const [4]u8, out: []u8) ?[]const u8 {
    // bounded: the widest dotted quad is fifteen characters; bufPrint refuses a buffer smaller
    // than that rather than writing a partial address, and null is this function's answer for
    // one it cannot render.
    return std.mem.print(out, "{d}.{d}.{d}.{d}", .{ addr[0], addr[1], addr[2], addr[3] }) catch null;
}

/// Render an IPv6 address (16 bytes, network order) into `out` in the canonical
/// text form: lowercase hex, no leading zeros in a group, and the LONGEST run of
/// two or more all-zero groups (leftmost on a tie) replaced by "::". A single
/// zero group is written as "0" — shortening it would produce two different
/// spellings of one address, and an address that is the identity behind a rate
/// limit bucket or an audit row must have exactly one spelling.
///
/// An IPv4-mapped address (::ffff:a.b.c.d) is rendered as the dotted quad it
/// carries, so a client that reached a dual-stack listener over IPv4 is
/// identified by the same string an IPv4-only listener would have reported.
///
/// Returns null only if `out` is too small (see MAX_IP_TEXT_LEN).
pub fn formatIpv6(addr: *const [16]u8, out: []u8) ?[]const u8 {
    // ::ffff:a.b.c.d — the form a dual-stack (IPV6_V6ONLY=0) listener reports
    // for an IPv4 peer.
    if (std.mem.allEqual(u8, addr[0..10], 0) and addr[10] == 0xff and addr[11] == 0xff) {
        return formatIpv4(addr[12..16], out);
    }

    // bounded: the eight sixteen-bit groups of an IPv6 address, filled from the sixteen bytes
    // of the fixed-size address this function takes.
    var groups: [8]u16 = undefined;
    for (&groups, 0..) |*g, i| g.* = (@as(u16, addr[i * 2]) << 8) | addr[i * 2 + 1];

    // Longest zero run, leftmost wins ties; runs shorter than 2 are not elided.
    var best_start: usize = 0;
    var best_len: usize = 0;
    var i: usize = 0;
    while (i < groups.len) {
        if (groups[i] != 0) {
            i += 1;
            continue;
        }
        var j = i;
        while (j < groups.len and groups[j] == 0) j += 1;
        if (j - i > best_len) {
            best_len = j - i;
            best_start = i;
        }
        i = j;
    }
    if (best_len < 2) best_len = 0;

    var n: usize = 0;
    var g: usize = 0;
    while (g < groups.len) {
        if (best_len != 0 and g == best_start) {
            if (n + 2 > out.len) return null;
            out[n] = ':';
            out[n + 1] = ':';
            n += 2;
            g += best_len;
            continue;
        }
        // Separator, unless the "::" we just wrote already supplies one.
        if (n > 0 and out[n - 1] != ':') {
            if (n + 1 > out.len) return null;
            out[n] = ':';
            n += 1;
        }
        const written = std.mem.print(out[n..], "{x}", .{groups[g]}) catch return null;
        n += written.len;
        g += 1;
    }
    return out[0..n];
}

/// A connection's peer as the kernel reported it: an IPv4 or IPv6 address and
/// port. IPv4 occupies the first four bytes of `addr`.
pub const PeerAddr = struct {
    v6: bool,
    port: u16,
    // bounded: an IPv6 address is sixteen bytes by definition (sockaddr_in6's
    // in6_addr), an IPv4 one four; nothing longer is ever stored here.
    addr: [16]u8,
};

/// Read the peer out of a sockaddr the kernel filled (`len` bytes of it), or
/// null for a family with no IP to report (a unix-socket peer) or a sockaddr
/// truncated short of its family's size.
fn peerFromSockaddr(ss: *const std.c.sockaddr.storage, len: std.posix.socklen_t) ?PeerAddr {
    var peer: PeerAddr = .{ .v6 = false, .port = 0, .addr = @splat(0) };
    switch (ss.family) {
        std.c.AF.INET => {
            if (len < @sizeOf(std.c.sockaddr.in)) return null;
            const v4: *const std.c.sockaddr.in = @ptrCast(@alignCast(ss));
            peer.port = std.mem.bigToNative(u16, v4.port);
            // v4.addr is the in_addr (network byte order); its 4 bytes are the
            // dotted quad in order.
            // bounded: four bytes from a four-byte in_addr into the first four of sixteen.
            @memcpy(peer.addr[0..4], std.mem.asBytes(&v4.addr)[0..4]);
        },
        std.c.AF.INET6 => {
            if (len < @sizeOf(std.c.sockaddr.in6)) return null;
            const v6: *const std.c.sockaddr.in6 = @ptrCast(@alignCast(ss));
            peer.v6 = true;
            peer.port = std.mem.bigToNative(u16, v6.port);
            peer.addr = v6.addr;
        },
        else => return null,
    }
    return peer;
}

// ── Peer table: the address accept() already handed over, indexed by fd ─────
//
// A TCP connection's peer is fixed for its whole life, and accept() returns it
// at no extra cost. Asking the kernel again with getpeername() on every request
// was a syscall per request — on macOS ~2.6 µs, 3.5 % of a reactor worker's
// samples serving plaintext. The listener records the peer here when it
// accepts, so every request on the connection reads it from memory.
//
// Correct by construction, no clearing on close: the ONLY writer is the accept
// loop (one thread), and it overwrites the slot for every fd it accepts —
// recording "nothing" for a family with no IP — BEFORE the connection reaches a
// reactor or a worker. An fd number reused after a close therefore always
// carries its new connection's peer by the time anything can read it. The
// reader is the thread that owns the connection, after a kernel/queue hand-off
// from the accept loop; the release/acquire pair on `meta` states that order
// in Zig's model as well.
//
// The table is an anonymous mapping (zero pages, nothing recorded) sized from
// RLIMIT_NOFILE like the reactor's fd tables, so only the pages that hold live
// fds are ever touched. An fd beyond it — only reachable if the limit is raised
// after startup — is answered by getpeername().
const PeerSlot = extern struct {
    addr_lo: std.atomic.Value(u64),
    addr_hi: std.atomic.Value(u64),
    // RECORDED | (v6 << 16) | port; 0 = nothing recorded for this fd.
    meta: std.atomic.Value(u32),
    _pad: u32,
};
const PEER_RECORDED: u32 = 1 << 31;
const PEER_V6: u32 = 1 << 16;
var peer_slots: []PeerSlot = &.{};

/// The fd-indexed table size every server table uses: RLIMIT_NOFILE, clamped
/// to [4096, 2^20].
pub fn fdTableCapacity() usize {
    var rl: std.c.rlimit = undefined;
    const soft: usize = if (std.c.getrlimit(.NOFILE, &rl) == 0 and rl.cur != std.c.RLIM.INFINITY)
        @intCast(rl.cur)
    else
        1 << 20;
    return std.math.clamp(soft, 4096, 1 << 20);
}

/// Map the peer table. Called once at server start, before the listener
/// accepts; an in-process restart keeps the existing table (every fd it
/// accepts overwrites its slot). Without a table every lookup is getpeername().
pub fn initPeerTable() void {
    if (peer_slots.len != 0) return;
    const n = fdTableCapacity();
    const bytes = std.posix.mmap(
        null,
        n * @sizeOf(PeerSlot),
        .{ .READ = true, .WRITE = true },
        .{ .TYPE = .PRIVATE, .ANONYMOUS = true },
        -1,
        0,
    ) catch return;
    const base: [*]PeerSlot = @ptrCast(bytes.ptr);
    // bounded: the mapping above is exactly n slots long.
    peer_slots = base[0..n];
}

/// Record the peer of a freshly accepted `fd` (null: no IP to report). The
/// accept loop's call, for every fd it accepts.
fn recordPeer(fd: std.posix.fd_t, peer: ?PeerAddr) void {
    if (fd < 0) return;
    // checked: fd is non-negative on the line above, and an fd_t fits a usize.
    const index: usize = @intCast(fd);
    if (index >= peer_slots.len) return;
    const slot = &peer_slots[index];
    const p = peer orelse {
        slot.meta.store(0, .release);
        return;
    };
    slot.addr_lo.store(std.mem.readInt(u64, p.addr[0..8], .little), .monotonic);
    slot.addr_hi.store(std.mem.readInt(u64, p.addr[8..16], .little), .monotonic);
    slot.meta.store(PEER_RECORDED | (if (p.v6) PEER_V6 else 0) | p.port, .release);
}

/// The peer of `fd`: the accept-time record when there is one, else the
/// kernel's answer (an fd beyond the table, or one the listener did not accept).
pub fn peerOf(fd: std.posix.fd_t) ?PeerAddr {
    if (fd >= 0) {
        // checked: fd is non-negative on the line above, and an fd_t fits a usize.
        const index: usize = @intCast(fd);
        if (index < peer_slots.len) return recordedPeer(&peer_slots[index]) orelse askKernel(fd);
    }
    return askKernel(fd);
}

/// What the accept loop recorded in `slot`, or null when it recorded nothing.
fn recordedPeer(slot: *const PeerSlot) ?PeerAddr {
    const meta = slot.meta.load(.acquire);
    if (meta & PEER_RECORDED == 0) return null;
    // checked: the low sixteen bits of `meta` are the port recordPeer stored there.
    const port: u16 = @truncate(meta);
    var p: PeerAddr = .{ .v6 = meta & PEER_V6 != 0, .port = port, .addr = undefined };
    std.mem.writeInt(u64, p.addr[0..8], slot.addr_lo.load(.monotonic), .little);
    std.mem.writeInt(u64, p.addr[8..16], slot.addr_hi.load(.monotonic), .little);
    return p;
}

/// The kernel's answer for `fd`'s peer.
fn askKernel(fd: std.posix.fd_t) ?PeerAddr {
    // sockaddr_storage, not sockaddr_in: getpeername truncates to the buffer it
    // is given, so an IPv4-sized buffer cannot describe an IPv6 peer.
    var ss: std.c.sockaddr.storage = std.mem.zeroes(std.c.sockaddr.storage);
    var addr_len: std.posix.socklen_t = @sizeOf(std.c.sockaddr.storage);
    if (std.c.getpeername(fd, @ptrCast(&ss), &addr_len) != 0) return null;
    return peerFromSockaddr(&ss, addr_len);
}

/// Build the ASGI-shaped `(ip: str, port: int)` peer tuple for a connected
/// socket, or null when the address is unavailable (getpeername failed) or the
/// peer is on neither IPv4 nor IPv6 (a unix-socket peer has no IP to report).
///
/// The single authority for "who is on the other end of this fd": both the
/// HTTP request scope and the WebSocket handshake read the peer through this,
/// so the trusted-proxy policy that decides whether a forwarding header may be
/// believed is fed the same address on both protocols. That makes the family
/// handling load-bearing: collapsing every IPv6 client to one address (or to
/// the loopback default the Python side falls back to when the peer is unknown)
/// would put all of them in a single rate-limit bucket and a single audit
/// identity.
pub fn buildPeerTuple(fd: std.posix.fd_t) ?*PyObject {
    const peer = peerOf(fd) orelse return null;

    // bounded: MAX_IP_TEXT_LEN is the widest textual IP form - 45 characters for an IPv4-mapped
    // IPv6 address - and both formatters refuse rather than overrun.
    var ip_buf: [MAX_IP_TEXT_LEN]u8 = undefined;
    const ip: []const u8 = if (peer.v6)
        formatIpv6(&peer.addr, &ip_buf) orelse return null
    else
        formatIpv4(peer.addr[0..4], &ip_buf) orelse return null;

    // A textual IP is ASCII, so the lossless decoder cannot fail on content —
    // but using it keeps every wire-bytes→str site on a constructor that can
    // never leave a pending exception on a reused worker thread state.
    const py_ip = newStrLossless(ip) orelse return null;
    const py_port = c.PyLong_FromLong(@as(c_long, peer.port)) orelse {
        c.Py_DecRef(py_ip);
        return null;
    };
    const tup = c.PyTuple_New(2) orelse {
        c.Py_DecRef(py_ip);
        c.Py_DecRef(py_port);
        return null;
    };
    // PyTuple_SetItem STEALS both references — no decref of py_ip/py_port after.
    _ = c.PyTuple_SetItem(tup, 0, py_ip);
    _ = c.PyTuple_SetItem(tup, 1, py_port);
    return tup;
}

pub fn newBytes(data: []const u8) ?*PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes; there is no allocation this process can hold that is not.
    return c.PyBytes_FromStringAndSize(@ptrCast(data.ptr), @intCast(data.len));
}

pub fn newInt(val: i64) ?*PyObject {
    return c.PyLong_FromLongLong(val);
}

pub fn newDict() ?*PyObject {
    return c.PyDict_New();
}

// ── frozendict (PEP 814) ────────────────────────────────────────────────────
//
// A `frozendict` is NOT a dict subclass: `PyDict_Check` is false for one. The
// platform's rule is that a frozendict is a mapping everywhere a mapping is
// READ — the read-side dict functions (`PyDict_Next`, `PyDict_GetItem*`,
// `PyDict_Size`, `PyDict_Contains`) accept either kind, which the test at the
// bottom of this file holds — and is refused by name everywhere native code
// would WRITE into the mapping it was handed. A read site asks `isAnyDict`; a
// write site asks `isFrozenDict` before it writes.

/// A `frozendict`, or an instance of a subclass of one.
pub fn isFrozenDict(o: *PyObject) bool {
    return c.PyObject_TypeCheck(o, &c.PyFrozenDict_Type) != 0;
}

/// A dict or a frozendict (or a subclass of either): `PyAnyDict_Check`.
/// The dict check runs first, so a dict pays exactly what `PyDict_Check` did.
pub fn isAnyDict(o: *PyObject) bool {
    return c.PyDict_Check(o) != 0 or isFrozenDict(o);
}

/// EXACTLY a dict or a frozendict: `PyAnyDict_CheckExact`. Both have the same
/// method set on the read side, so a lookup that may skip asking the type for
/// a method on an exact dict may skip it on an exact frozendict too.
pub fn isAnyDictExact(o: *PyObject) bool {
    return c.PyDict_CheckExact(o) != 0 or c.Py_IS_TYPE(o, &c.PyFrozenDict_Type) != 0;
}

/// A NEW dict holding the items of `mapping` (a dict or a frozendict), for a
/// site that reads a frozendict where it was declared or required to hold a
/// dict: a lax `dict` field given one, a constructor's keyword mapping, a
/// render's private copy of its context. A dict is copied by `PyDict_Copy`,
/// which clones its key table. Null with the exception set when the copy
/// failed.
pub fn dictFromAnyDict(mapping: *PyObject) ?*PyObject {
    if (c.PyDict_Check(mapping) != 0) return c.PyDict_Copy(mapping);
    const out = c.PyDict_New() orelse return null;
    if (c.PyDict_Merge(out, mapping, 1) != 0) {
        c.Py_DecRef(out);
        return null;
    }
    return out;
}

/// `dict[key] = val` for a C-string key, with a BORROWED value (the dict takes
/// its own reference), for the snapshot dicts a diagnostic or stats call builds
/// on demand — never a request path, which uses `names.zig` keys.
///
/// The key is built un-interned. `PyDict_SetItemString` interns it, and
/// interning takes the interpreter's one intern lock on every call, a lock
/// every thread interning anything queues on; a key read back by Python
/// compares equal by value, so nothing is gained for it.
pub fn dictSetCStr(dict: *PyObject, key: [*:0]const u8, val: *PyObject) bool {
    const k = c.PyUnicode_FromString(key) orelse return false;
    defer c.Py_DecRef(k);
    return c.PyDict_SetItem(dict, k, val) == 0;
}

/// `dict[key] = val` where `val` is a NEW reference this call consumes.
///
/// PyDict_SetItem does not steal: it takes its own reference to the value, so a
/// value built inline for it (`py.newInt(...)` as the argument) is one
/// reference the caller can never drop — a leaked object per field per call.
/// This takes the constructor's result directly, null included (the
/// constructor's own error is left set), and drops the caller's reference
/// whether or not the set succeeded. The key is built as `dictSetCStr` builds
/// it: un-interned, for a snapshot dict.
pub fn dictSetStringOwned(dict: *PyObject, key: [*:0]const u8, val: ?*PyObject) bool {
    const v = val orelse return false;
    defer c.Py_DecRef(v);
    return dictSetCStr(dict, key, v);
}

/// `dict[key] = val` with both a borrowed key and a NEW-reference value the
/// call consumes; see `dictSetStringOwned`.
pub fn dictSetOwned(dict: *PyObject, key: *PyObject, val: ?*PyObject) bool {
    const v = val orelse return false;
    defer c.Py_DecRef(v);
    return c.PyDict_SetItem(dict, key, v) == 0;
}

/// The singletons as BORROWED references, for an argument to an API that
/// takes its own reference (PyDict_SetItem, PyList_Append, …). `pyNone()` and
/// friends return a new reference for a function's own return value; passed
/// to a non-stealing API that reference is never dropped.
pub fn borrowedNone() *PyObject {
    return @ptrCast(&c._Py_NoneStruct);
}

pub fn borrowedTrue() *PyObject {
    return @ptrCast(&c._Py_TrueStruct);
}

pub fn borrowedFalse() *PyObject {
    return @ptrCast(&c._Py_FalseStruct);
}

// ── Strong-reference reads from a shared container (free threading) ─────────
//
// With the GIL gone, ONE C-API call on a dict or a list is still atomic — the
// container takes its own per-object lock — but a BORROWED reference that
// call hands back is not protected by anything once it returns. Another
// thread can delete or replace that entry the next instant, dropping the
// container's reference, and the object is freed while native code is still
// reading it: `PyDict_GetItem`, `PyDict_GetItemWithError`,
// `PyDict_GetItemString`, `_PyDict_GetItem_KnownHash`, `PyList_GetItem`,
// `PyList_GET_ITEM` and `PyDict_Next`'s out-parameters all have that shape. A
// `Py_IncRef` written right after the call does not close the window; it is
// the window. The calls below take the reference INSIDE the container's lock.
//
// A container that is private to the call — built by it, or an argument no
// other thread can reach — has no second writer, and the borrowed form is
// kept there with a `// local:` statement saying why; the gate
// `tests/test_native_borrowed_refs.py` refuses a borrowed read without one.

/// A Python exception is set; the caller propagates it or clears it.
pub const PyError = error{PythonError};

/// `d[key]` as a NEW reference, null when the key is absent (nothing set), or
/// `error.PythonError` with the exception set (an unhashable key, a `__eq__`
/// that raised, `d` not a dict). One `PyDict_GetItemRef`: the reference is
/// taken under the dict's lock, so it is the get+incref the borrowed form
/// spelled as two calls, at the cost of one. Accepts a frozendict.
///
/// The error is a Zig error rather than a third pointer value so that no
/// caller can mistake a failed lookup for a miss: `try` or `catch` is
/// required at every call.
pub fn dictGetRef(d: *PyObject, key: *PyObject) PyError!?*PyObject {
    var found: ?*PyObject = null;
    return switch (c.PyDict_GetItemRef(d, key, &found)) {
        1 => found,
        0 => null,
        else => error.PythonError,
    };
}

/// `l[i]` as a NEW reference (`PyList_GetItemRef`), or `error.PythonError`
/// with an IndexError set when `i` is past the list's CURRENT end — which, on
/// a list another thread (or a callback this loop ran) shrank, is a length
/// read before the loop started, not a bug to assert on.
pub fn listGetRef(l: *PyObject, i: Py_ssize_t) PyError!*PyObject {
    return c.PyList_GetItemRef(l, i) orelse error.PythonError;
}

/// Refuse a list whose length changed while native code walked it — read past
/// a shrunken end, or grown past the length the walk began with. Raised as a
/// RuntimeError, as Python refuses a dict that changes size under its
/// iterator, rather than writing a result the list never was at any one
/// moment (an item past the new end used to come out as `null`, or as a
/// missing entry). `during` names the walk: "JSON serialization",
/// "model_dump".
pub noinline fn setListResized(comptime during: []const u8, size_at_start: anytype) void {
    setError(
        "list changed size during " ++ during ++ " (it held {d} items when the walk began)",
        .{size_at_start},
    );
}

/// One object's critical section — `Py_BEGIN_CRITICAL_SECTION(obj)` /
/// `Py_END_CRITICAL_SECTION()`, which are block macros C has and Zig does not.
///
/// `PyDict_Next` over a dict another thread may write needs it: the iteration
/// position indexes the dict's entry table, and a concurrent resize or delete
/// between two steps moves the table under it. Held, no other thread mutates
/// the object until `end`.
///
/// Two properties bind its use. (1) The section is SUSPENDED, not held,
/// whenever the body blocks — enters another object's critical section while
/// another thread holds it, or runs Python that waits — so another thread can
/// mutate in that gap: `PyDict_Next` stays memory-safe across it — it
/// bounds-checks the position against the current table — but can skip or
/// repeat an entry, and every key and value it yields must be held by a strong
/// reference before the body runs anything (CPython's own `dict_repr` shape).
/// (2) The struct is linked into the thread state while active, so it must
/// stay where `begin` saw it: declare it as a local `var` and call
/// `begin`/`end` on that variable, LIFO with any other section, `end` on every
/// path (`defer`).
pub const CriticalSection = struct {
    cs: c.PyCriticalSection = undefined,

    pub fn begin(self: *CriticalSection, obj: *PyObject) void {
        c.PyCriticalSection_Begin(&self.cs, obj);
    }

    pub fn end(self: *CriticalSection) void {
        c.PyCriticalSection_End(&self.cs);
    }
};

/// One key/value step of a `DictItems` walk, valid until the next `next()` or
/// `end()` — so a body may call Python (a `__str__`, a `default=` hook, a
/// nested dict's own walk) and still use the key afterwards, even if that
/// Python deleted the entry. The walk holds them STRONGLY whenever the step
/// could reach Python; a step that cannot is read borrowed (see `isLeaf`).
pub const DictItem = struct { key: *PyObject, value: *PyObject };

/// `PyDict_Next` over a dict (or a frozendict) another thread may be writing,
/// in CPython's `dict_repr` shape: the dict's critical section for the whole
/// walk — one begin and one end per dict, never per item — and a strong
/// reference to each key and value for the step that uses it.
///
/// An exact frozendict takes no section: it cannot change, so there is
/// nothing to exclude. A mutation the body itself makes (a value's `__str__`
/// that writes back into the dict it came from) is not refused — the section
/// is reentrant for its own thread — and, as with any suspension, the walk
/// may then skip or repeat an entry but never reads freed memory.
///
/// Use: `var it = py.DictItems.init(d); it.begin(); defer it.end();
/// while (it.next()) |item| { ... }` — `begin` on the variable in place (see
/// `CriticalSection`).
/// Whether `v` is a value no serialiser or reader in this extension reaches
/// Python through: an exact `str`, `int`, `float` or `bool`, or `None`.
/// Subclasses are not leaves — their `__str__`/`__index__` are Python.
pub fn isLeaf(v: *PyObject) bool {
    return c.PyUnicode_CheckExact(v) != 0 or
        c.PyLong_CheckExact(v) != 0 or
        c.PyFloat_CheckExact(v) != 0 or
        c.PyBool_Check(v) != 0 or
        v == @as(*PyObject, @ptrCast(&c._Py_NoneStruct));
}

pub const DictItems = struct {
    dict: *PyObject,
    pos: Py_ssize_t = 0,
    section: CriticalSection = .{},
    locked: bool = false,
    held: ?DictItem = null,

    pub fn init(dict: *PyObject) DictItems {
        return .{ .dict = dict };
    }

    pub fn begin(self: *DictItems) void {
        if (c.Py_IS_TYPE(self.dict, &c.PyFrozenDict_Type) != 0) return;
        self.section.begin(self.dict);
        self.locked = true;
    }

    /// The next item, or null at the end. Drops the previous step's
    /// references first.
    pub fn next(self: *DictItems) ?DictItem {
        self.release();
        var key: ?*PyObject = null;
        var value: ?*PyObject = null;
        // guarded: inside this walk's critical section (or over an immutable
        // frozendict); the borrowed key and value are increfed before anything
        // else runs.
        if (c.PyDict_Next(self.dict, &self.pos, &key, &value) == 0) return null;
        const k = key.?;
        const v = value.?;
        // Borrowed is safe, and free, in two cases. A frozendict is
        // immutable: nothing can remove the entry, and the dict holds both.
        // And a step whose key is an exact str and whose value is a leaf,
        // under the section: no other thread mutates the dict while it is
        // held, and serialising a leaf runs no Python and blocks on
        // nothing, so the section cannot be suspended during the step.
        // Holding every step strongly cost the JSON writer 10-15 % on a
        // dict of scalars (json_dumps row, 1/8/24 threads).
        if (!self.locked or (c.PyUnicode_CheckExact(k) != 0 and isLeaf(v))) {
            return .{ .key = k, .value = v };
        }
        const item: DictItem = .{ .key = incref(k), .value = incref(v) };
        self.held = item;
        return item;
    }

    pub fn end(self: *DictItems) void {
        self.release();
        if (self.locked) {
            self.section.end();
            self.locked = false;
        }
    }

    fn release(self: *DictItems) void {
        if (self.held) |item| {
            c.Py_DecRef(item.key);
            c.Py_DecRef(item.value);
            self.held = null;
        }
    }
};

/// The longest sequence CPython can be asked for: it states every length,
/// index and size as a `Py_ssize_t`, so a list longer than that has no
/// representation on the other side of the call.
pub const MAX_PY_SEQUENCE_LEN: usize = @intCast(std.math.maxInt(c.Py_ssize_t));

/// `size` as the `Py_ssize_t` a CPython sequence call takes, or a refusal.
///
/// Separated from `newList` so the bound can be driven one over without an
/// interpreter: `newList`'s only job after this is the C call.
pub fn sequenceLen(size: usize) bounds.BoundError!Py_ssize_t {
    return bounds.castSize(Py_ssize_t, size);
}

/// A new list of `size` entries, all of them NULL for the caller to fill.
///
/// This is where the extension argues about list lengths, once, so that no
/// list-returning function has to argue about it again at its own call.
///
/// The argument: a list is created to hold objects this process already has —
/// rows it decoded, parameters it parsed, entries of a collection it is
/// walking — and every one of those objects occupies at least one byte of an
/// address space that a `Py_ssize_t` indexes. A count of them therefore cannot
/// exceed `MAX_PY_SEQUENCE_LEN` on any machine this runs on. That argument is
/// about the callers, though, and a caller can be wrong, so it is not left as
/// the comment it used to be: a size past the bound is REFUSED with a
/// `ValueError` rather than cast down into a shorter list that the fill loop
/// would then write past the end of.
pub fn newList(size: usize) ?*PyObject {
    const n = sequenceLen(size) catch {
        setValueError(
            "list: {d} entries, past the {d} a Python sequence can hold",
            .{ size, MAX_PY_SEQUENCE_LEN },
        );
        return null;
    };
    return c.PyList_New(n);
}

/// `PyTuple_New(size)`, refusing a size past what a Python sequence holds,
/// as `newList` does.
pub fn newTuple(size: usize) ?*PyObject {
    const n = sequenceLen(size) catch {
        setValueError(
            "tuple: {d} entries, past the {d} a Python sequence can hold",
            .{ size, MAX_PY_SEQUENCE_LEN },
        );
        return null;
    };
    return c.PyTuple_New(n);
}

pub fn createModule(def: *PyModuleDef) ?*PyObject {
    return c.PyModule_Create(def);
}

pub fn moduleAddObject(module: *PyObject, name: [*:0]const u8, obj: *PyObject) bool {
    return c.PyModule_AddObject(module, name, obj) == 0;
}

pub fn parseArgs(args: ?*PyObject, fmt: [*:0]const u8, ptrs: anytype) bool {
    return @call(.auto, c.PyArg_ParseTuple, .{ args, fmt } ++ ptrs) != 0;
}

const std = @import("std");
const builtin = @import("builtin");

// ── Locks without an Io: std's Mutex/Condition (std.Io, since 0.16) take an `Io` ──
// ── per call, and these threads (server workers, CPython's) run under none.    ──
pub const Mutex = struct {
    inner: std.c.pthread_mutex_t = std.c.PTHREAD_MUTEX_INITIALIZER,
    pub fn lock(self: *Mutex) void {
        _ = std.c.pthread_mutex_lock(&self.inner);
    }
    pub fn unlock(self: *Mutex) void {
        _ = std.c.pthread_mutex_unlock(&self.inner);
    }
    /// True if the lock was taken without waiting. A false answer means
    /// somebody else holds it and the caller has NOT taken it — which is how a
    /// contended acquisition can be counted separately from a free one.
    pub fn tryLock(self: *Mutex) bool {
        return std.c.pthread_mutex_trylock(&self.inner) == .SUCCESS;
    }
    /// Take the lock on a thread that may hold a Python thread state, for a
    /// lock some holder calls into Python under — the discipline CPython's own
    /// PyMutex keeps. Uncontended it is one trylock. Contended, the thread lets
    /// go of its thread state while it waits and takes it back once it holds
    /// the lock.
    ///
    /// Why: on the free-threaded build a stop-the-world pause (a collection an
    /// allocation started, an import's lock wait, a type-cache clear) proceeds
    /// only once every attached thread reaches a safe point. A holder that runs
    /// Python under the lock can stop at one with the lock held; a second
    /// thread blocked on the lock while ATTACHED never reaches one, and the
    /// pause waits for it forever. Waiting detached, the second thread is not
    /// one the pause waits for. So every site that takes such a lock uses this,
    /// never `lock` — `scripts/test_native_mutex_no_python.py` holds the driver
    /// to it. A thread with no thread state (a native route's worker) takes the
    /// lock exactly as `lock` would.
    pub fn lockDetaching(self: *Mutex) void {
        if (self.tryLock()) return;
        const saved: ?*PyThreadState = if (PyThreadState_GetUnchecked() != null) PyEval_SaveThread() else null;
        _ = std.c.pthread_mutex_lock(&self.inner);
        if (saved) |ts| PyEval_RestoreThread(ts);
    }

    /// Take a lock whose holders only ever run a few dozen instructions under
    /// it: try for a bounded spin before parking. A pthread mutex parks a
    /// contended locker in the kernel at once and every contended unlock is a
    /// wake syscall, so W threads that each hold a lock for ~50 ns convoy behind
    /// one another's kernel hand-offs (the reactor's shard queue: 8 % of every
    /// worker's samples waiting on it at 10 workers, the unlock wake 7 % more).
    /// The spin resolves a hold that short in user space; a holder that is
    /// slower than the spin still gets a parked waiter. Never for a lock
    /// anything runs Python or a syscall under.
    pub fn lockSpinning(self: *Mutex) void {
        var spins: u32 = 0;
        while (spins < LOCK_SPIN_LIMIT) : (spins += 1) {
            if (self.tryLock()) return;
            std.atomic.spinLoopHint();
        }
        _ = std.c.pthread_mutex_lock(&self.inner);
    }
};

/// Trylock attempts `Mutex.lockSpinning` makes before parking — a few
/// microseconds, well past a short critical section, well short of a time slice.
const LOCK_SPIN_LIMIT: u32 = 128;

pub const RwLock = struct {
    // Zig's `pthread_rwlock_t` carries per-platform DEFAULT field values that
    // form a valid static initializer (on Darwin: `sig = 0x2DA8B3B4`, the
    // `_PTHREAD_RWLOCK_SIG_init` magic; on Linux: all-zero, i.e.
    // PTHREAD_RWLOCK_INITIALIZER). `std.mem.zeroes` DESTROYS that default —
    // on Darwin it left `sig = 0`, an invalid signature, so every
    // `pthread_rwlock_rdlock`/`wrlock` returned EINVAL and silently acquired
    // NOTHING. That turned every RwLock into a no-op → real data races under
    // free-threading (metric label maps, response cache) → SIGSEGV. Use the
    // type's own default initializer instead, which is correct on all targets.
    inner: std.c.pthread_rwlock_t = .{},
    pub fn lock(self: *RwLock) void {
        _ = std.c.pthread_rwlock_wrlock(&self.inner);
    }
    pub fn unlock(self: *RwLock) void {
        _ = std.c.pthread_rwlock_unlock(&self.inner);
    }
    pub fn lockShared(self: *RwLock) void {
        _ = std.c.pthread_rwlock_rdlock(&self.inner);
    }
    pub fn unlockShared(self: *RwLock) void {
        _ = std.c.pthread_rwlock_unlock(&self.inner);
    }
};

pub const Condition = struct {
    inner: std.c.pthread_cond_t = std.c.PTHREAD_COND_INITIALIZER,
    pub fn signal(self: *Condition) void {
        _ = std.c.pthread_cond_signal(&self.inner);
    }
    pub fn broadcast(self: *Condition) void {
        _ = std.c.pthread_cond_broadcast(&self.inner);
    }
    pub fn wait(self: *Condition, mutex: *Mutex) void {
        _ = std.c.pthread_cond_wait(&self.inner, &mutex.inner);
    }
};

// ── Wall clock without an Io: std's clocks are std.Io.Clock (since 0.16) ──
pub fn nanoTimestamp() i128 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
    return @as(i128, ts.sec) * std.time.ns_per_s + ts.nsec;
}

pub fn timestamp() i64 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.REALTIME, &ts);
    return @intCast(ts.sec);
}

// ── Sleep without an Io: std's sleep is std.Io (since 0.16) ──
pub fn sleep(ns: u64) void {
    var ts: std.c.timespec = .{
        // checked: ns is a u64 of nanoseconds, so ns / 1e9 is at most about 1.8e10 seconds, far
        // inside the timespec field.
        .sec = @intCast(ns / std.time.ns_per_s),
        // checked: a remainder modulo 1e9 is in [0, 999999999].
        .nsec = @intCast(ns % std.time.ns_per_s),
    };
    _ = std.c.nanosleep(&ts, &ts);
}

// ── Sockets without an Io: std's networking is std.Io.net (since 0.16) ──
pub const NetStream = struct {
    handle: std.posix.fd_t,

    pub fn read(self: NetStream, buf: []u8) !usize {
        const rc = std.c.read(self.handle, buf.ptr, buf.len);
        if (rc < 0) return error.ReadFailed;
        if (rc == 0) return error.EndOfStream;
        // checked: the branch above returns for every negative rc, and the kernel never reports
        // more bytes than the buffer it was given.
        return @intCast(rc);
    }

    pub fn write(self: NetStream, data: []const u8) !usize {
        while (true) {
            const rc = std.c.write(self.handle, data.ptr, data.len);
            if (rc < 0) {
                // Signals are installed without SA_RESTART, so a benign EINTR must
                // be retried rather than reported as a write failure (which would
                // desync a keep-alive connection). Any other errno is a genuine
                // failure — the caller must close the connection.
                if (std.c.errno(rc) == .INTR) continue;
                return error.WriteFailed;
            }
            // A 0-byte return makes no forward progress; treat it as a failure so
            // writeAll can't spin forever on it (mirrors writevAll's rc==0 guard).
            if (rc == 0) return error.WriteFailed;
            // checked: the branch above returns for every negative rc, and the kernel never
            // reports more bytes than the buffer it was given.
            return @intCast(rc);
        }
    }

    pub fn writeAll(self: NetStream, data: []const u8) !void {
        var written: usize = 0;
        while (written < data.len) {
            const n = try self.write(data[written..]);
            written += n;
        }
    }

    // Max non-empty segments gathered into a single `writev`. Response paths use
    // ≤4 (header, cors/extra_headers, trailer, body); frames use 2.
    pub const MAX_IOV = 8;

    /// Write N byte segments as a single `writev` syscall instead of N separate
    /// `write` calls — no copy of any segment (notably the response body).
    /// Empty segments are skipped. Partial writes are handled correctly across
    /// segment boundaries by advancing an intra-segment offset and re-issuing
    /// `writev` for the unwritten tail. The common case is exactly one syscall.
    pub fn writeAllVectored(self: NetStream, segments: []const []const u8) !void {
        // bounded: MAX_IOV segments, and the loop below stops filling at that count and issues
        // the writev for what it has rather than writing past it.
        var iov: [MAX_IOV]std.posix.iovec_const = undefined;
        var count: usize = 0;
        for (segments) |seg| {
            if (seg.len == 0) continue; // writev on a 0-length iovec is wasteful
            if (count == MAX_IOV) {
                // More non-empty segments than one writev batch can hold — flush
                // what we've gathered so far, preserving order, then continue.
                try self.writevAll(iov[0..count]);
                count = 0;
            }
            iov[count] = .{ .base = seg.ptr, .len = seg.len };
            count += 1;
        }
        if (count == 0) return;
        try self.writevAll(iov[0..count]);
    }

    /// Flush a prepared iovec array, tolerating partial writes.
    fn writevAll(self: NetStream, iov: []std.posix.iovec_const) !void {
        var start: usize = 0;
        while (start < iov.len) {
            // bounded: the loop condition is start < iov.len, so the difference is
            // 1..iov.len; every caller builds iov from a fixed small array (a frame
            // header plus a payload), far inside the c_int this narrows to.
            const rc = std.c.writev(self.handle, iov[start..].ptr, @intCast(iov.len - start));
            if (rc < 0) {
                // EINTR (no SA_RESTART) → retry without advancing. Any other errno
                // — including EAGAIN from an SO_SNDTIMEO timeout on a stalled
                // (zero-window) client — is a genuine failure: return so the caller
                // closes the connection instead of continuing a desynced keep-alive.
                if (std.c.errno(rc) == .INTR) continue;
                return error.WriteFailed;
            }
            // checked: the branch above returns for every negative rc, and writev reports at
            // most the bytes the iovec described.
            var advanced: usize = @intCast(rc);
            if (advanced == 0) return error.WriteFailed; // no progress → avoid spin
            while (advanced > 0 and start < iov.len) {
                const seg = &iov[start];
                if (advanced >= seg.len) {
                    advanced -= seg.len;
                    start += 1;
                } else {
                    seg.base += advanced;
                    seg.len -= advanced;
                    advanced = 0;
                }
            }
        }
    }

    /// Two-segment convenience wrapper (e.g. a frame header + its payload).
    pub fn writeAllVectored2(self: NetStream, a: []const u8, b: []const u8) !void {
        return self.writeAllVectored(&.{ a, b });
    }

    pub fn close(self: NetStream) void {
        _ = std.c.close(self.handle);
    }

    pub const TryReadResult = union(enum) {
        n: usize,
        would_block,
        closed,
    };

    /// Single-attempt, non-blocking read via a per-call MSG_DONTWAIT flag —
    /// unlike toggling O_NONBLOCK on the fd, this leaves the socket's
    /// blocking mode (and therefore `write`/`writeAll`) completely
    /// unaffected. Used by the WebSocket receive path to avoid handing a
    /// blocking read off to a thread pool when no thread-hop is needed
    /// (see websocket_server.zig's tryRecvFrame).
    pub fn tryRead(self: NetStream, buf: []u8) TryReadResult {
        const rc = std.c.recv(self.handle, buf.ptr, buf.len, std.c.MSG.DONTWAIT);
        if (rc == 0) return .closed;
        if (rc < 0) {
            return switch (std.c.errno(rc)) {
                .AGAIN, .INTR => .would_block,
                else => .closed,
            };
        }
        // checked: every negative rc is handled by the branch above, so this is a non-negative
        // count no larger than the buffer offered.
        return .{ .n = @intCast(rc) };
    }

    pub const TryWriteResult = union(enum) {
        n: usize,
        would_block,
        closed,
    };

    /// Single-attempt, non-blocking send of one contiguous buffer via a per-call
    /// MSG_DONTWAIT flag — the send-side mirror of tryRead. Leaves the socket's
    /// blocking mode (and therefore the blocking write/recv fallbacks) untouched,
    /// unlike toggling O_NONBLOCK on the fd. EAGAIN → .would_block (caller buffers
    /// the unsent tail and waits for writability via asyncio add_writer); EINTR is
    /// retried. This is what keeps one slow/zero-window WebSocket consumer from
    /// stalling the shared event-loop thread (head-of-line blocking).
    pub fn trySend(self: NetStream, data: []const u8) TryWriteResult {
        while (true) {
            const rc = std.c.send(self.handle, data.ptr, data.len, std.c.MSG.DONTWAIT);
            // checked: the test on this line admits only rc >= 0.
            if (rc >= 0) return .{ .n = @intCast(rc) };
            switch (std.c.errno(rc)) {
                .INTR => continue,
                // EWOULDBLOCK == EAGAIN on darwin and Linux, so one arm covers both.
                .AGAIN => return .would_block,
                else => return .closed,
            }
        }
    }

    /// Vectored form of trySend: a single non-blocking `sendmsg` over several
    /// segments, so the common fully-sent case costs one syscall and zero copies
    /// (the caller copies only the unsent remainder into its outbound buffer).
    /// Used for the send fast path — [frame header, payload] in one call.
    pub fn trySendv(self: NetStream, iov: []const std.posix.iovec_const) TryWriteResult {
        while (true) {
            const msg: std.c.msghdr_const = .{
                .name = null,
                .namelen = 0,
                .iov = iov.ptr,
                // bounded: every caller passes a fixed small array — the send fast
                // path builds exactly [header, payload] — so this is 1 or 2.
                .iovlen = @intCast(iov.len),
                .control = null,
                .controllen = 0,
                .flags = 0,
            };
            const rc = std.c.sendmsg(self.handle, &msg, std.c.MSG.DONTWAIT);
            // checked: the test on this line admits only rc >= 0.
            if (rc >= 0) return .{ .n = @intCast(rc) };
            switch (std.c.errno(rc)) {
                .INTR => continue,
                .AGAIN => return .would_block,
                else => return .closed,
            }
        }
    }
};

// ── Listening sockets without an Io: std.Io.net (since 0.16) needs an Io ──
extern "c" fn socket(domain: c_uint, sock_type: c_uint, protocol: c_uint) c_int;
extern "c" fn inet_pton(af: c_int, src: [*:0]const u8, dst: *anyopaque) c_int;

/// IPV6_V6ONLY is not in std.c: 27 on the BSDs/darwin, 26 on Linux.
const IPV6_V6ONLY: c_int = switch (builtin.target.os.tag) {
    .linux => 26,
    else => 27,
};

/// Listen backlog. Env HYPER_LISTEN_BACKLOG. The kernel clamps this to somaxconn
/// (kern.ipc.somaxconn on darwin, net.core.somaxconn on Linux) — raise the
/// sysctl too if you need a deeper accept queue. The old hardcoded 128 was
/// exactly macOS's default somaxconn, so the accept queue filled and dropped
/// SYNs under connection storms before userspace could shed.
///
/// 4096 (Linux's own default somaxconn), not 1024: a load generator that opens
/// N keep-alive connections at once needs an accept queue DEEPER than N, because
/// the queue must absorb the whole burst while the acceptor drains it. At
/// backlog == burst size the listener sits on a knife edge, and on overflow
/// Linux (tcp_abort_on_overflow=0) DROPS the client's final ACK rather than
/// resetting: the client believes it is connected, sends its request, and waits
/// through an exponential SYN-ACK backoff — zero responses, zero errors on
/// either side. Headroom here is the difference between "served" and "silently
/// invisible" for those connections.
const DEFAULT_LISTEN_BACKLOG: c_uint = 4096;

fn getListenBacklog() c_uint {
    const env_ptr = std.c.getenv("HYPER_LISTEN_BACKLOG") orelse return DEFAULT_LISTEN_BACKLOG;
    const env_val = std.mem.sliceTo(env_ptr, 0);
    const parsed = std.fmt.parseInt(c_uint, env_val, 10) catch return DEFAULT_LISTEN_BACKLOG;
    if (parsed == 0) return DEFAULT_LISTEN_BACKLOG;
    return parsed;
}

/// TCP_NODELAY (disable Nagle) is on by default; HYPER_TCP_NODELAY=0 opts out.
fn tcpNoDelayEnabled() bool {
    const env_ptr = std.c.getenv("HYPER_TCP_NODELAY") orelse return true;
    const env_val = std.mem.sliceTo(env_ptr, 0);
    return !std.mem.eql(u8, env_val, "0");
}

// Resolved once before any thread starts (server_run → resolveNetConfig), then
// read-only for the serving lifetime — no lock, no race. `getenv` is a linear
// scan of `environ`, and setTcpNoDelay used to call it once per ACCEPTED
// connection, i.e. inside the accept-queue drain loop where every microsecond of
// per-connection setup shrinks the burst the listener can absorb before the
// kernel silently drops connections.
var tcp_nodelay_resolved: bool = true;
/// The backlog actually handed to listen(). Recorded there rather than resolved
/// at server_run time because the socket is bound by _server_new, which runs
/// first — so this is what the kernel was asked for, not what it would be asked
/// for if it were asked again.
var listen_backlog_used: c_uint = DEFAULT_LISTEN_BACKLOG;

/// Resolve the py.zig-owned socket knobs once. Call from server startup, before
/// the accept loop and any worker thread exists.
pub fn resolveNetConfig() void {
    tcp_nodelay_resolved = tcpNoDelayEnabled();
}

/// The resolved values, for the native configuration snapshot.
pub fn resolvedTcpNoDelay() bool {
    return tcp_nodelay_resolved;
}

pub fn resolvedListenBacklog() c_uint {
    return listen_backlog_used;
}

pub const TcpServer = struct {
    stream: NetStream,

    pub const Connection = struct {
        stream: NetStream,
    };

    /// The address in the OTHER family that names the same place as `host`, or
    /// null when there is none to name.
    ///
    /// Only the unspecified and loopback literals have a counterpart, because
    /// only they mean a PLACE ("everywhere", "this machine") rather than one
    /// particular interface address. A server asked for a specific address was
    /// asked for exactly that, and gets exactly that.
    ///
    /// "::" is absent on purpose: a wildcard IPv6 listener is already bound with
    /// IPV6_V6ONLY cleared below, so it accepts IPv4 through the same socket and
    /// a second listener would only collide with it.
    pub fn companionHost(host: []const u8) ?[]const u8 {
        if (std.mem.eql(u8, host, "0.0.0.0")) return "::";
        if (std.mem.eql(u8, host, "127.0.0.1")) return "::1";
        if (std.mem.eql(u8, host, "::1")) return "127.0.0.1";
        return null;
    }

    /// Bind the listener for the other family of a host that has one, so a
    /// default-configured server answers an IPv6 client as readily as an IPv4
    /// one. Returns null when the host has no counterpart, and also when the
    /// bind fails — a machine with IPv6 switched off must still start, serving
    /// the family it does have.
    ///
    /// The companion is bound IPv6-ONLY. The two sockets then partition the
    /// families cleanly instead of competing for the same wildcard: "::" with
    /// V6ONLY cleared alongside an existing "0.0.0.0" listener is a conflict on
    /// the same port, not a second listener.
    pub fn initCompanion(host: []const u8, port: u16) ?TcpServer {
        const other = companionHost(host) orelse return null;
        // bounded: the companion listener is an optimisation - a second address family on the
        // same port - and null is this function's documented "there is no companion" answer,
        // which the caller already handles.
        return initListener(other, port, .exclusive_family) catch null;
    }

    /// Whether an AF_INET6 listener also answers IPv4 clients through the same
    /// socket (IPv4-mapped) or leaves that family to another listener.
    const V6Scope = enum { both_families, exclusive_family };

    pub fn init(host: []const u8, port: u16) !TcpServer {
        return initListener(host, port, .both_families);
    }

    fn initListener(host: []const u8, port: u16, v6_scope: V6Scope) !TcpServer {
        // NUL-terminate the host once — inet_pton takes a C string, and we try
        // it for both families.
        // bounded: the line below refuses a host at or past this length rather than copying
        // part of it, so the @memcpy and the NUL after it both fit.
        var host_buf: [256]u8 = undefined;
        if (host.len >= host_buf.len) return error.HostTooLong;
        @memcpy(host_buf[0..host.len], host);
        host_buf[host.len] = 0;

        // An IPv6 literal host ("::", "::1", a global address) binds an AF_INET6
        // listener. At `.both_families` IPV6_V6ONLY is cleared, so one socket
        // serves both families and an IPv4 client arrives as an IPv4-mapped peer
        // that buildPeerTuple renders back to its dotted quad. Any other host
        // keeps the AF_INET socket unchanged.
        var v6: std.c.sockaddr.in6 = std.mem.zeroes(std.c.sockaddr.in6);
        const is_v6 = inet_pton(std.c.AF.INET6, @ptrCast(&host_buf), &v6.addr) == 1;

        const family: c_uint = if (is_v6) std.c.AF.INET6 else std.c.AF.INET;
        const sock = socket(family, std.c.SOCK.STREAM, 0);
        if (sock < 0) return error.SocketFailed;
        // Close the socket fd on any error before we hand it off in the return
        // value (HostTooLong / InvalidAddress / BindFailed / ListenFailed all
        // used to leak it). On success no error fires, so the fd survives.
        errdefer _ = std.c.close(sock);

        // SO_REUSEADDR — use platform-correct constants. The old call passed
        // Linux's SOL_SOCKET=1/SO_REUSEADDR=2, which are wrong on darwin
        // (SOL_SOCKET=0xffff, SO_REUSEADDR=4) so it failed silently there.
        // Direct libc call (see py.setTcpNoDelay): std.posix.setsockopt asserts
        // `unreachable` on unexpected errnos, which panics under ReleaseSafe;
        // best-effort here, so ignore the result.
        var optval: c_int = 1;
        _ = std.c.setsockopt(sock, @as(c_int, std.posix.SOL.SOCKET), @as(c_int, std.posix.SO.REUSEADDR), std.mem.asBytes(&optval), @sizeOf(c_int));

        if (is_v6) {
            // Dual-stack: clear the kernel default (V6ONLY=1 on Linux, and on
            // darwin) so the wildcard "::" also accepts IPv4 connections
            // instead of silently serving half the internet. A companion
            // listener sets it instead, leaving IPv4 to the socket that already
            // has it.
            var v6only: c_int = if (v6_scope == .both_families) 0 else 1;
            _ = std.c.setsockopt(sock, @as(c_int, std.c.IPPROTO.IPV6), @as(c_int, IPV6_V6ONLY), std.mem.asBytes(&v6only), @sizeOf(c_int));
            v6.family = std.c.AF.INET6;
            v6.port = std.mem.nativeToBig(u16, port);
            if (std.c.bind(sock, @ptrCast(&v6), @sizeOf(std.c.sockaddr.in6)) < 0) return error.BindFailed;
        } else {
            var addr: std.c.sockaddr.in = std.mem.zeroes(std.c.sockaddr.in);
            addr.family = std.c.AF.INET;
            addr.port = std.mem.nativeToBig(u16, port);
            if (inet_pton(std.c.AF.INET, @ptrCast(&host_buf), &addr.addr) != 1) return error.InvalidAddress;
            if (std.c.bind(sock, @ptrCast(&addr), @sizeOf(std.c.sockaddr.in)) < 0) return error.BindFailed;
        }
        listen_backlog_used = getListenBacklog();
        if (std.c.listen(sock, listen_backlog_used) < 0) return error.ListenFailed;

        return .{ .stream = .{ .handle = sock } };
    }

    /// Non-throwing accept for the non-blocking drain loop. Distinguishes an
    /// empty accept queue (.drained) from a transient interrupt (.retry) and
    /// real failures (.fatal), so the loop can drain the queue in one wakeup
    /// without spinning on errors.
    pub const AcceptResult = union(enum) {
        conn: Connection,
        drained, // EWOULDBLOCK/EAGAIN — accept queue empty
        retry, // EINTR — interrupted before a connection was accepted
        fatal, // ECONNABORTED/EMFILE/… — stop draining this wakeup
    };

    /// Per-connection socket setup for a freshly accepted fd. Deliberately NOT
    /// done inside tryAccept: the caller drains the whole kernel accept queue
    /// first and applies this afterwards, so the queue empties at the accept()
    /// syscall rate instead of the (much slower) accept+setup rate. A connection
    /// storm that outruns the drain is dropped by the kernel with NO error
    /// visible to either side, so drain speed is a correctness property.
    pub fn prepareAccepted(fd: std.posix.fd_t) void {
        // On BSD/macOS accept() inherits O_NONBLOCK from the (now non-blocking)
        // listen socket, but the request path does blocking reads with
        // SO_RCVTIMEO (both threaded and reactor modes) — so force the accepted
        // socket back to blocking. Harmless on Linux, where it isn't inherited.
        setBlocking(fd);
        setTcpNoDelay(fd);
    }

    /// Accept one connection and record its peer (the address accept() fills
    /// in — no extra syscall) in the peer table before anything else sees the fd.
    pub fn tryAccept(self: *TcpServer) AcceptResult {
        var ss: std.c.sockaddr.storage = undefined;
        var addr_len: std.posix.socklen_t = @sizeOf(std.c.sockaddr.storage);
        const fd = std.c.accept(self.stream.handle, @ptrCast(&ss), &addr_len);
        if (fd >= 0) {
            recordPeer(fd, peerFromSockaddr(&ss, addr_len));
            return .{ .conn = .{ .stream = .{ .handle = fd } } };
        }
        // EWOULDBLOCK == EAGAIN on both darwin and Linux, so one check covers both.
        return switch (std.c._errno().*) {
            @backingInt(std.c.E.AGAIN) => .drained,
            @backingInt(std.c.E.INTR) => .retry,
            else => .fatal,
        };
    }

    /// Make the listen socket non-blocking so the accept loop can drain the
    /// kernel accept queue in one wakeup (accept until EWOULDBLOCK) instead of
    /// one connection per poll().
    pub fn setNonBlocking(self: *TcpServer) void {
        const flags = std.c.fcntl(self.stream.handle, std.c.F.GETFL, @as(c_int, 0));
        if (flags < 0) return;
        _ = std.c.fcntl(self.stream.handle, std.c.F.SETFL, flags | @as(c_int, @bitCast(std.posix.O{ .NONBLOCK = true })));
    }

    pub fn deinit(self: *TcpServer) void {
        self.stream.close();
    }
};

/// Best-effort TCP_NODELAY on an accepted connection. Nagle + the peer's
/// delayed-ACK can add up to ~40ms to small keep-alive responses; disabling it
/// removes the keep-alive/reactor latency floor. Failures are ignored — a slow
/// socket is better than a refused connection. Toggle off via HYPER_TCP_NODELAY=0.
/// (Matches websocket_server.zig's per-upgrade setTcpNoDelay, extended to every
/// HTTP connection with an env opt-out.)
pub fn setTcpNoDelay(fd: std.posix.fd_t) void {
    if (!tcp_nodelay_resolved) return;
    var one: c_int = 1;
    // Direct libc call, NOT std.posix.setsockopt. That wrapper asserts
    // `unreachable` on EBADF/ENOTSOCK/EINVAL — exactly the errnos a peer that
    // has already closed/reset the just-accepted socket produces — and the
    // `catch {}` cannot catch a panic raised INSIDE the wrapper. Under
    // ReleaseFast the unreachable is silent UB (NODELAY quietly not set);
    // under ReleaseSafe it panics and takes down the server thread (observed
    // as 55 malformed-request fuzz failures). This is best-effort by design,
    // so the result is ignored.
    _ = std.c.setsockopt(fd, @as(c_int, std.posix.IPPROTO.TCP), @as(c_int, std.posix.TCP.NODELAY), &one, @sizeOf(c_int));
}

/// Clear O_NONBLOCK on a socket (force blocking). Best-effort.
pub fn setBlocking(fd: std.posix.fd_t) void {
    const flags = std.c.fcntl(fd, std.c.F.GETFL, @as(c_int, 0));
    if (flags < 0) return;
    const nonblock: c_int = @bitCast(std.posix.O{ .NONBLOCK = true });
    _ = std.c.fcntl(fd, std.c.F.SETFL, flags & ~nonblock);
}

// ── Files without an Io: std's files are std.Io.Dir/File (since 0.16) ──
// std.c.Stat / std.c.fstat evaluate to `void` on Linux (still so in 0.17) because the
// platform module routes through std.posix.system.* instead. To stay portable
// across both macOS and Linux without reaching for either of those broken
// abstractions, we use lseek(fd, 0, SEEK_END) for size() — the lseek API is
// stable in libc on every POSIX platform.
const SEEK_SET: c_int = 0;
const SEEK_END: c_int = 2;

pub const NativeFile = struct {
    fd: std.posix.fd_t,

    pub fn open(path: []const u8) !NativeFile {
        // Need null-terminated path for libc
        // bounded: the line below refuses a path at or past this length rather than copying
        // part of it; 4096 is PATH_MAX on every target this builds for.
        var path_buf: [4096]u8 = undefined;
        if (path.len >= path_buf.len) return error.PathTooLong;
        @memcpy(path_buf[0..path.len], path);
        path_buf[path.len] = 0;
        const fd = std.c.open(@ptrCast(&path_buf), std.c.O{}, @as(std.c.mode_t, 0));
        if (fd < 0) return error.FileNotFound;
        return .{ .fd = fd };
    }

    pub fn close(self: NativeFile) void {
        _ = std.c.close(self.fd);
    }

    /// Returns file size in bytes.
    ///
    /// SIDE EFFECT: leaves the file position at 0 (start). Original
    /// implementation used fstat which didn't move position, but
    /// std.c.fstat is `void` on Linux (0.16 and 0.17). Current callers (server.zig
    /// serveFile, static_helpers hashing) always seekTo(range_start)
    /// or readAll-from-start AFTER calling size(), so the reset to 0
    /// is harmless or actively desired. If you add a caller that
    /// relies on the file's current position being preserved, save
    /// it via seek-CUR before calling size() and restore after.
    pub fn size(self: NativeFile) !u64 {
        const end = std.c.lseek(self.fd, 0, SEEK_END);
        if (end < 0) return error.StatFailed;
        _ = std.c.lseek(self.fd, 0, SEEK_SET); // restore position to start
        // checked: the branch above returns error.StatFailed for a negative offset, so this is
        // a non-negative file size.
        return @intCast(end);
    }

    pub fn seekTo(self: NativeFile, pos: u64) !void {
        // bounded: pos is an offset within a file this process stat-ed, so it is
        // at most the size the same syscall reported — an off_t by construction.
        _ = std.c.lseek(self.fd, @intCast(pos), 0); // SEEK_SET = 0
    }

    pub fn read(self: NativeFile, buf: []u8) !usize {
        const rc = std.c.read(self.fd, buf.ptr, buf.len);
        if (rc < 0) return error.ReadFailed;
        // checked: the branch above returns for every negative rc, and the kernel never reports
        // more bytes than the buffer it was given.
        return @intCast(rc);
    }

    pub fn readAll(self: NativeFile, buf: []u8) !usize {
        var total: usize = 0;
        while (total < buf.len) {
            const n = try self.read(buf[total..]);
            if (n == 0) break;
            total += n;
        }
        return total;
    }
};

// ── Directories without an Io: std.Io.Dir (since 0.16) needs an Io ──
pub const max_path_bytes = 4096;

// The libc `struct dirent` layout is PLATFORM-SPECIFIC — Linux has no
// d_namlen and a 256-byte d_name; macOS/BSD have d_namlen and a 1024-byte
// d_name at a different offset. Declaring one hardcoded layout (the macOS one)
// made `entry.d_namlen` read garbage on Linux and slice d_name out of bounds.
// Match each target exactly; the name length is derived from the NUL
// terminator below, never from a field that may not exist.
const DirEnt = switch (builtin.target.os.tag) {
    .linux => extern struct {
        d_ino: u64,
        d_off: u64,
        d_reclen: u16,
        d_type: u8,
        // bounded: the kernel's own struct dirent layout for this platform; the field is 256
        // bytes because that is what the ABI defines, and the name inside it is NUL-terminated
        // by the kernel.
        d_name: [256]u8,
    },
    .macos, .ios, .tvos, .watchos, .freebsd, .openbsd, .netbsd, .dragonfly => extern struct {
        d_ino: u64,
        d_seekoff: u64,
        d_reclen: u16,
        d_namlen: u16,
        d_type: u8,
        // bounded: the kernel's own struct dirent layout for this platform; the field is 1024
        // bytes because that is what the ABI defines, and the name inside it is NUL-terminated
        // by the kernel.
        d_name: [1024]u8,
    },
    else => @compileError("DirEnt: unsupported target OS — add its struct dirent layout"),
};
extern "c" fn opendir(path: [*:0]const u8) ?*anyopaque;
extern "c" fn readdir(dir: *anyopaque) ?*DirEnt;
extern "c" fn closedir(dir: *anyopaque) c_int;

pub const DirEntry = struct {
    name: []const u8,
    kind: Kind,
    pub const Kind = enum { file, directory, other };
};

pub const DirIterator = struct {
    handle: *anyopaque,

    pub fn next(self: *DirIterator) ?DirEntry {
        while (true) {
            const entry = readdir(self.handle) orelse return null;
            // d_name is always NUL-terminated; derive the length from that,
            // NOT from d_namlen (absent on Linux). Bounded by the array size,
            // so it can never read past the buffer.
            const name = std.mem.sliceTo(&entry.d_name, 0);
            // Skip . and ..
            if (std.mem.eql(u8, name, ".") or std.mem.eql(u8, name, "..")) continue;
            const kind: DirEntry.Kind = switch (entry.d_type) {
                4 => .directory, // DT_DIR
                8 => .file, // DT_REG
                else => .other,
            };
            return .{ .name = name, .kind = kind };
        }
    }

    pub fn close(self: *DirIterator) void {
        _ = closedir(self.handle);
    }
};

pub fn openDirAbsolute(path: []const u8) !DirIterator {
    var path_buf: [max_path_bytes]u8 = undefined;
    if (path.len >= path_buf.len) return error.PathTooLong;
    @memcpy(path_buf[0..path.len], path);
    path_buf[path.len] = 0;
    const handle = opendir(@ptrCast(&path_buf)) orelse return error.OpenDirFailed;
    return .{ .handle = handle };
}

// Thread states, typed as CPython declares them (the translated headers).
pub const PyThreadState = c.PyThreadState;
pub const PyInterpreterState = c.PyInterpreterState;
pub const PyEval_SaveThread = c.PyEval_SaveThread;
pub const PyEval_RestoreThread = c.PyEval_RestoreThread;
// The calling thread's ATTACHED thread state, or null when it has none
// attached (never attached, or detached by PyEval_SaveThread). Never fails,
// and is safe to call from a detached or foreign thread. Since CPython 3.13.
pub const PyThreadState_GetUnchecked = c.PyThreadState_GetUnchecked;

// Per-worker thread state — cheaper than PyGILState_Ensure/Release on every call.
// Create one PyThreadState per OS thread at startup; reuse for every request.
pub const PyEval_AcquireThread = c.PyEval_AcquireThread;
pub const PyEval_ReleaseThread = c.PyEval_ReleaseThread;
pub const PyThreadState_New = c.PyThreadState_New;
pub const PyThreadState_Clear = c.PyThreadState_Clear;
pub const PyThreadState_DeleteCurrent = c.PyThreadState_DeleteCurrent;
pub const PyInterpreterState_Get = c.PyInterpreterState_Get;
// PyInterpreterState_Main reads the interpreter state from the runtime
// singleton. Unlike PyInterpreterState_Get, it does NOT require the calling
// OS thread to already have a PyThreadState attached — which is exactly the
// situation a freshly spawned worker is in before it bootstraps its first
// tstate (PyInterpreterState_Get aborts the process with "Fatal Python error:
// ... no active thread state" there). Available since CPython 3.13.
pub const PyInterpreterState_Main = c.PyInterpreterState_Main;

// Typed bindings: the translated headers declare these returning C pointers
// (`[*c]PyObject`); declared here with optional pointers so every caller's
// null check is the type system's, not a convention.
// Fast call API — avoids arg tuple/dict construction for simple cases.
pub extern fn PyObject_CallNoArgs(callable: *c.PyObject) ?*c.PyObject;
pub extern fn PyObject_Vectorcall(
    callable: *c.PyObject,
    args: [*]const ?*c.PyObject,
    nargsf: usize,
    kwnames: ?*c.PyObject,
) ?*c.PyObject;

// Tuple access — used to unpack (status, content_type, body) response tuples.
pub extern fn PyTuple_GetItem(op: *c.PyObject, i: c.Py_ssize_t) ?*c.PyObject;

// Pre-sized dict construction — avoids the resize-during-population penalty
// when we already know the final column count. Used by db_query_dicts to
// allocate an exactly-sized hash table up front. This is a private CPython
// API but has been stable since 3.6 and is widely used internally.
pub extern fn _PyDict_NewPresized(minused: c.Py_ssize_t) ?*c.PyObject;

// ── Strict numeric environment knobs ────────────────────────────────────────

/// 1*DIGIT check: non-empty and every byte in '0'..'9'.
pub fn isAllAsciiDigits(s: []const u8) bool {
    if (s.len == 0) return false;
    for (s) |ch| {
        if (ch < '0' or ch > '9') return false;
    }
    return true;
}

/// Read a numeric `HYPER_*` environment knob strictly, reporting a value it
/// cannot use instead of silently discarding it.
///
/// `std.fmt.parseInt` accepts a leading '+' and '_' digit separators, so
/// `HYPER_THREAD_POOL_SIZE="1_0"` quietly meant 10 and `"+64"` quietly meant 64
/// — and every caller's `catch` then fell through to its automatic default with
/// no diagnostic at all, so a typo produced a differently-configured server that
/// looked perfectly healthy. Only a plain run of ASCII digits is accepted here;
/// anything else is printed at startup and the documented fallback is used, so
/// the operator learns about it from the log rather than from a capacity graph.
pub fn envUnsigned(name: [*:0]const u8, fallback: u64) u64 {
    const env_ptr = std.c.getenv(name) orelse return fallback;
    const raw = std.mem.sliceTo(env_ptr, 0);
    if (!isAllAsciiDigits(raw)) {
        std.debug.print(
            "⚠️  {s}=\"{s}\" is not a plain decimal number — ignoring it, using {d}\n",
            .{ std.mem.sliceTo(name, 0), raw, fallback },
        );
        return fallback;
    }
    return std.fmt.parseInt(u64, raw, 10) catch {
        std.debug.print(
            "⚠️  {s}=\"{s}\" is too large to use — ignoring it, using {d}\n",
            .{ std.mem.sliceTo(name, 0), raw, fallback },
        );
        return fallback;
    };
}

// ── Peer address formatting tests ────────────────────────────────────────────
//
// The peer IP is an identity: it selects a rate-limit bucket and lands in the
// audit log. Two spellings of one address, or one spelling shared by many
// addresses, both break that, so the canonical form is pinned here.

fn expectIpv6(expected: []const u8, bytes: [16]u8) !void {
    var buf: [MAX_IP_TEXT_LEN]u8 = undefined;
    const got = formatIpv6(&bytes, &buf) orelse return error.FormatFailed;
    try std.testing.expectEqualStrings(expected, got);
}

test "formatIpv6 compresses the longest zero run" {
    try expectIpv6("::", @as([16]u8, @splat(0)));
    try expectIpv6("::1", @as([15]u8, @splat(0)) ++ [_]u8{1});
    try expectIpv6("2001:db8::1", [_]u8{ 0x20, 0x01, 0x0d, 0xb8 } ++ @as([10]u8, @splat(0)) ++ [_]u8{ 0x00, 0x01 });
    try expectIpv6("2001:db8::", [_]u8{ 0x20, 0x01, 0x0d, 0xb8 } ++ @as([12]u8, @splat(0)));
    try expectIpv6("fe80::202:b3ff:fe1e:8329", [_]u8{ 0xfe, 0x80, 0, 0, 0, 0, 0, 0, 0x02, 0x02, 0xb3, 0xff, 0xfe, 0x1e, 0x83, 0x29 });
}

test "formatIpv6 leaves a single zero group uncompressed" {
    // One zero group must stay "0": eliding it would give the same address two
    // spellings, so the same client could occupy two rate-limit buckets.
    try expectIpv6(
        "2001:db8:0:1:1:1:1:1",
        [_]u8{ 0x20, 0x01, 0x0d, 0xb8, 0, 0, 0, 1, 0, 1, 0, 1, 0, 1, 0, 1 },
    );
}

test "formatIpv6 picks the leftmost of two equally long zero runs" {
    // 1:0:0:1:0:0:1:1 — two runs of two; the first one is the one elided.
    try expectIpv6(
        "1::1:0:0:1:1",
        [_]u8{ 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 1, 0, 1 },
    );
}

test "formatIpv6 writes groups lowercase with no leading zeros" {
    try expectIpv6(
        "abcd:ef01:2345:6789:a:b:c:d",
        [_]u8{ 0xab, 0xcd, 0xef, 0x01, 0x23, 0x45, 0x67, 0x89, 0, 0x0a, 0, 0x0b, 0, 0x0c, 0, 0x0d },
    );
}

test "formatIpv6 renders an IPv4-mapped peer as its dotted quad" {
    // A dual-stack listener reports an IPv4 client as ::ffff:a.b.c.d; it must
    // come out as the same string an IPv4-only listener would have reported,
    // or the proxy allow-list and the rate limiter see a different client.
    try expectIpv6(
        "192.168.1.9",
        @as([10]u8, @splat(0)) ++ [_]u8{ 0xff, 0xff, 192, 168, 1, 9 },
    );
    try expectIpv6("255.255.255.255", @as([10]u8, @splat(0)) ++ [_]u8{ 0xff, 0xff, 255, 255, 255, 255 });
}

test "formatIpv6 fills no more than MAX_IP_TEXT_LEN" {
    var buf: [MAX_IP_TEXT_LEN]u8 = undefined;
    const widest: [16]u8 = @splat(0xff);
    const got = formatIpv6(&widest, &buf) orelse return error.FormatFailed;
    try std.testing.expectEqualStrings("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", got);
    // A buffer one byte short of the rendering must be refused, not overrun.
    var tight: [8]u8 = undefined;
    try std.testing.expect(formatIpv6(&widest, &tight) == null);
}

test "formatIpv4 renders the dotted quad in wire order" {
    var buf: [MAX_IP_TEXT_LEN]u8 = undefined;
    const got = formatIpv4(&[_]u8{ 10, 0, 0, 254 }, &buf) orelse return error.FormatFailed;
    try std.testing.expectEqualStrings("10.0.0.254", got);
}

test "sequenceLen refuses a count past what a Py_ssize_t states" {
    try std.testing.expectEqual(@as(Py_ssize_t, 0), try sequenceLen(0));
    try std.testing.expectEqual(
        @as(Py_ssize_t, @intCast(MAX_PY_SEQUENCE_LEN)),
        try sequenceLen(MAX_PY_SEQUENCE_LEN),
    );
    // One over the bound the proof names: the answer is a refusal, not a
    // wrapped-negative length that PyList_New would read as an error and that
    // a fill loop would walk off the end of.
    try std.testing.expectError(
        bounds.BoundError.Overflow,
        sequenceLen(MAX_PY_SEQUENCE_LEN + 1),
    );
    try std.testing.expectError(
        bounds.BoundError.Overflow,
        sequenceLen(std.math.maxInt(usize)),
    );
}

// ── frozendict read-side contract ────────────────────────────────────────────
//
// The template engine, the JSON writer and the model validator read a
// frozendict through the same dict functions they read a dict with. That is
// CPython's documented intent for PEP 814, and it is held here function by
// function, against the interpreter this extension is built for, rather than
// assumed: a function that turned out to refuse a frozendict would report a
// miss (or a pending exception) on every lookup into one.

fn ensureInterpreter() void {
    if (c.Py_IsInitialized() == 0) c.Py_Initialize();
}

/// `frozendict({"a": 1, "b": "x"})`, a new reference.
fn testFrozenDict() !*PyObject {
    const d = c.PyDict_New() orelse return error.NoMemory;
    defer c.Py_DecRef(d);
    if (!dictSetStringOwned(d, "a", c.PyLong_FromLong(1))) return error.SetFailed;
    if (!dictSetStringOwned(d, "b", c.PyUnicode_FromString("x"))) return error.SetFailed;
    return c.PyFrozenDict_New(d) orelse error.NoMemory;
}

test "frozendict: the type checks tell it from a dict and from each other" {
    ensureInterpreter();
    const fd = try testFrozenDict();
    defer c.Py_DecRef(fd);
    const d = c.PyDict_New() orelse return error.NoMemory;
    defer c.Py_DecRef(d);
    const l = c.PyList_New(0) orelse return error.NoMemory;
    defer c.Py_DecRef(l);

    try std.testing.expect(c.PyDict_Check(fd) == 0);
    try std.testing.expect(isFrozenDict(fd));
    try std.testing.expect(isAnyDict(fd));
    try std.testing.expect(isAnyDictExact(fd));
    try std.testing.expect(!isFrozenDict(d));
    try std.testing.expect(isAnyDict(d));
    try std.testing.expect(isAnyDictExact(d));
    try std.testing.expect(!isAnyDict(l));
    try std.testing.expect(!isAnyDictExact(l));
}

test "frozendict: every read-side dict function the native code relies on accepts one" {
    ensureInterpreter();
    const fd = try testFrozenDict();
    defer c.Py_DecRef(fd);
    const key_a = c.PyUnicode_FromString("a") orelse return error.NoMemory;
    defer c.Py_DecRef(key_a);
    const key_z = c.PyUnicode_FromString("z") orelse return error.NoMemory;
    defer c.Py_DecRef(key_z);

    // PyDict_Size / PyDict_GET_SIZE
    try std.testing.expectEqual(@as(Py_ssize_t, 2), c.PyDict_Size(fd));
    try std.testing.expectEqual(@as(Py_ssize_t, 2), c.PyDict_GET_SIZE(fd));
    try std.testing.expect(c.PyErr_Occurred() == null);

    // PyDict_GetItem (borrowed, no error on a miss)
    const got = c.PyDict_GetItem(fd, key_a) orelse return error.Missing;
    try std.testing.expectEqual(@as(c_long, 1), c.PyLong_AsLong(got));
    try std.testing.expect(c.PyDict_GetItem(fd, key_z) == null);
    try std.testing.expect(c.PyErr_Occurred() == null);

    // PyDict_GetItemWithError
    try std.testing.expect(c.PyDict_GetItemWithError(fd, key_a) != null);
    try std.testing.expect(c.PyDict_GetItemWithError(fd, key_z) == null);
    try std.testing.expect(c.PyErr_Occurred() == null);

    // _PyDict_GetItem_KnownHash (the batch validator's per-field lookup)
    const hash_a = c.PyObject_Hash(key_a);
    try std.testing.expect(c._PyDict_GetItem_KnownHash(fd, key_a, hash_a) != null);
    try std.testing.expect(c._PyDict_GetItem_KnownHash(fd, key_z, c.PyObject_Hash(key_z)) == null);
    try std.testing.expect(c.PyErr_Occurred() == null);

    // PyDict_GetItemRef (new reference; 1 found, 0 absent)
    var ref: ?*PyObject = null;
    try std.testing.expectEqual(@as(c_int, 1), c.PyDict_GetItemRef(fd, key_a, &ref));
    c.Py_DecRef(ref.?);
    try std.testing.expectEqual(@as(c_int, 0), c.PyDict_GetItemRef(fd, key_z, &ref));
    try std.testing.expect(c.PyErr_Occurred() == null);

    // PyDict_Contains
    try std.testing.expectEqual(@as(c_int, 1), c.PyDict_Contains(fd, key_a));
    try std.testing.expectEqual(@as(c_int, 0), c.PyDict_Contains(fd, key_z));

    // PyDict_Next walks every item, in insertion order.
    var pos: Py_ssize_t = 0;
    var k: ?*PyObject = null;
    var v: ?*PyObject = null;
    var seen: usize = 0;
    while (c.PyDict_Next(fd, &pos, &k, &v) != 0) seen += 1;
    try std.testing.expectEqual(@as(usize, 2), seen);

    // PyDict_Merge INTO a fresh dict FROM a frozendict: how a lax `dict`
    // field turns the frozendict it was given into the dict it declares.
    const into = c.PyDict_New() orelse return error.NoMemory;
    defer c.Py_DecRef(into);
    try std.testing.expectEqual(@as(c_int, 0), c.PyDict_Merge(into, fd, 1));
    try std.testing.expectEqual(@as(Py_ssize_t, 2), c.PyDict_Size(into));
    try std.testing.expect(c.PyDict_CheckExact(into) != 0);
}

test "frozendict: the write-side dict functions refuse one with an exception" {
    ensureInterpreter();
    const fd = try testFrozenDict();
    defer c.Py_DecRef(fd);
    const key = c.PyUnicode_FromString("c") orelse return error.NoMemory;
    defer c.Py_DecRef(key);
    try std.testing.expectEqual(@as(c_int, -1), c.PyDict_SetItem(fd, key, borrowedNone()));
    try std.testing.expect(c.PyErr_Occurred() != null);
    c.PyErr_Clear();
    try std.testing.expectEqual(@as(Py_ssize_t, 2), c.PyDict_Size(fd));
}

// ── strong-reference container reads ─────────────────────────────────────────

/// A dict `{"k": <a fresh int>}` and that int, both new references. The int
/// is past the small-int cache so its reference count is its own.
fn testDictWithFreshValue() !struct { dict: *PyObject, value: *PyObject } {
    const d = c.PyDict_New() orelse return error.NoMemory;
    errdefer c.Py_DecRef(d);
    const v = c.PyLong_FromLongLong(9_876_543_210) orelse return error.NoMemory;
    errdefer c.Py_DecRef(v);
    if (!dictSetCStr(d, "k", v)) return error.SetFailed;
    return .{ .dict = d, .value = v };
}

test "dictGetRef: a hit is a reference that outlives the entry" {
    ensureInterpreter();
    const t = try testDictWithFreshValue();
    defer c.Py_DecRef(t.dict);
    const key = c.PyUnicode_FromString("k") orelse return error.NoMemory;
    defer c.Py_DecRef(key);

    const got = (try dictGetRef(t.dict, key)) orelse return error.Missing;
    try std.testing.expect(got == t.value);
    // The entry goes and the test's own reference goes: the one dictGetRef
    // took is all that keeps the value, which is what a borrowed read lacked.
    try std.testing.expectEqual(@as(c_int, 0), c.PyDict_DelItem(t.dict, key));
    c.Py_DecRef(t.value);
    try std.testing.expectEqual(@as(Py_ssize_t, 1), c.Py_REFCNT(got));
    try std.testing.expectEqual(@as(c_longlong, 9_876_543_210), c.PyLong_AsLongLong(got));
    c.Py_DecRef(got);
}

test "dictGetRef: a miss is null with nothing set, a failed lookup is an error" {
    ensureInterpreter();
    const t = try testDictWithFreshValue();
    defer c.Py_DecRef(t.dict);
    defer c.Py_DecRef(t.value);
    const absent = c.PyUnicode_FromString("z") orelse return error.NoMemory;
    defer c.Py_DecRef(absent);
    try std.testing.expect((try dictGetRef(t.dict, absent)) == null);
    try std.testing.expect(c.PyErr_Occurred() == null);

    // A list is unhashable: `dict[[]]` raises TypeError, never a miss.
    const unhashable = c.PyList_New(0) orelse return error.NoMemory;
    defer c.Py_DecRef(unhashable);
    try std.testing.expectError(error.PythonError, dictGetRef(t.dict, unhashable));
    try std.testing.expect(c.PyErr_ExceptionMatches(c.PyExc_TypeError) != 0);
    c.PyErr_Clear();
}

test "dictGetRef reads a frozendict" {
    ensureInterpreter();
    const fd = try testFrozenDict();
    defer c.Py_DecRef(fd);
    const key_a = c.PyUnicode_FromString("a") orelse return error.NoMemory;
    defer c.Py_DecRef(key_a);
    const got = (try dictGetRef(fd, key_a)) orelse return error.Missing;
    defer c.Py_DecRef(got);
    try std.testing.expectEqual(@as(c_long, 1), c.PyLong_AsLong(got));
}

test "listGetRef: a hit is a strong reference, past the current end is an IndexError" {
    ensureInterpreter();
    const l = c.PyList_New(0) orelse return error.NoMemory;
    defer c.Py_DecRef(l);
    const v = c.PyLong_FromLongLong(9_876_543_211) orelse return error.NoMemory;
    try std.testing.expectEqual(@as(c_int, 0), c.PyList_Append(l, v));
    const got = try listGetRef(l, 0);
    // The list shrinks (what a callback, or another thread, may do between a
    // length read and the item read): the item is still held.
    try std.testing.expectEqual(@as(c_int, 0), c.PyList_SetSlice(l, 0, 1, null));
    c.Py_DecRef(v);
    try std.testing.expectEqual(@as(Py_ssize_t, 1), c.Py_REFCNT(got));
    c.Py_DecRef(got);
    try std.testing.expectError(error.PythonError, listGetRef(l, 0));
    try std.testing.expect(c.PyErr_ExceptionMatches(c.PyExc_IndexError) != 0);
    c.PyErr_Clear();
}

test "CriticalSection: begin and end pair on a dict, nested on another" {
    ensureInterpreter();
    const a = c.PyDict_New() orelse return error.NoMemory;
    defer c.Py_DecRef(a);
    const b = c.PyDict_New() orelse return error.NoMemory;
    defer c.Py_DecRef(b);
    var outer: CriticalSection = .{};
    outer.begin(a);
    // Entering b's section suspends a's; ending it resumes a's.
    var inner: CriticalSection = .{};
    inner.begin(b);
    try std.testing.expect(dictSetStringOwned(b, "x", c.PyLong_FromLong(1)));
    inner.end();
    try std.testing.expect(dictSetStringOwned(a, "y", c.PyLong_FromLong(2)));
    outer.end();
    try std.testing.expectEqual(@as(Py_ssize_t, 1), c.PyDict_Size(a));
    try std.testing.expectEqual(@as(Py_ssize_t, 1), c.PyDict_Size(b));
}

test "DictItems: a step that can reach Python outlives its entry; a leaf step is borrowed" {
    ensureInterpreter();
    const dict = c.PyDict_New() orelse return error.NoMemory;
    defer c.Py_DecRef(dict);
    // A leaf (exact int, outside the small-int cache so its count is real)
    // and a non-leaf (a list: serialising one walks it, which is where
    // Python can run).
    try std.testing.expect(dictSetStringOwned(dict, "j", c.PyLong_FromLongLong(9_876_543_210)));
    try std.testing.expect(dictSetStringOwned(dict, "k", c.PyList_New(0)));
    const key = c.PyUnicode_FromString("k") orelse return error.NoMemory;
    defer c.Py_DecRef(key);

    var it = DictItems.init(dict);
    it.begin();
    defer it.end();
    var seen: usize = 0;
    while (it.next()) |item| {
        seen += 1;
        if (c.PyList_CheckExact(item.value) != 0) {
            // The body deletes the entry it is reading: the walk's own
            // reference is what keeps the list alive.
            try std.testing.expectEqual(@as(c_int, 0), c.PyDict_DelItem(dict, key));
            try std.testing.expectEqual(@as(Py_ssize_t, 1), c.Py_REFCNT(item.value));
            try std.testing.expectEqual(@as(Py_ssize_t, 0), c.PyList_Size(item.value));
        } else {
            // Borrowed: the dict's reference is the only one.
            try std.testing.expectEqual(@as(Py_ssize_t, 1), c.Py_REFCNT(item.value));
            try std.testing.expectEqual(@as(c_longlong, 9_876_543_210), c.PyLong_AsLongLong(item.value));
        }
    }
    try std.testing.expectEqual(@as(usize, 2), seen);
}

test "DictItems: a frozendict is walked without a section" {
    ensureInterpreter();
    const fd = try testFrozenDict();
    defer c.Py_DecRef(fd);
    var it = DictItems.init(fd);
    it.begin();
    defer it.end();
    try std.testing.expect(!it.locked);
    var seen: usize = 0;
    while (it.next()) |_| seen += 1;
    try std.testing.expectEqual(@as(usize, 2), seen);
}
