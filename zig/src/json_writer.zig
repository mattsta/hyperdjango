// json_writer.zig — the one Python-object → JSON writer this extension owns.
//
// It lived inside main.zig and was reachable only from the `json_dumps_native`
// entry point, so every other native path that needed JSON for a Python value
// reached for `json.dumps` through the C API instead. On the query-parameter
// path that cost a `sys.modules` lookup and two shared reference counts —
// the module object and the `dumps` callable — per dict bound, which on a
// free-threaded interpreter is contention every worker pays on every JSONB
// write. Moving the writer here makes it importable by db.zig and leaves
// exactly one implementation of "what JSON does this value have".
//
// Three modes, because the callers want different answers to the same
// question (see `Mode`): a response body is rendered for a reader that must
// get SOMETHING valid, a bind parameter is rendered for PostgreSQL, which
// refuses a document it cannot parse and must refuse it by name here rather
// than at the server with the parameter's index lost, and a model's JSON form
// is rendered for the model that reads it back as the values that went in.

const std = @import("std");
const py = @import("py.zig");
const lifetime = @import("lifetime.zig");
const pynames = @import("names.zig");
const time_ops = @import("time_ops.zig");
const c = py.c;

/// Which caller is asking, and therefore what happens to a value JSON has no
/// spelling for.
///
/// `.response` renders a body: a non-finite float is written as the bare
/// `NaN` / `Infinity` / `-Infinity` token `json.dumps` writes and both
/// `json.loads` and this platform's parser read back as the float that went
/// in, and nesting past `RESPONSE_MAX_DEPTH` stops without an exception so
/// `json_dumps_native` can hand the object to `json.dumps`, which names a
/// circular reference precisely.
///
/// `.bind` renders a query parameter, and a parameter is refused rather than
/// substituted. PostgreSQL rejects `NaN` inside a json/jsonb value with
/// `invalid input syntax for type json`, naming neither the parameter nor the
/// key — which is what a caller binding a dict of measurements used to get —
/// so this mode raises a ValueError naming the value instead, and never
/// writes a `null` the caller did not pass. Its depth ceiling is
/// `BIND_MAX_DEPTH` because there is no fallback behind it: past that the
/// parameter is refused by name. And a stored document is read back untyped,
/// so a parameter holds JSON's own values only — None, bool, and an int,
/// float, str, list or dict (str keys) of exactly that type. A Decimal, a
/// datetime, a UUID, an enum member, a tuple, a frozendict, a set or bytes
/// would be written as its text, as an array or as an object and read back as
/// a str, a list or a dict — a different value — so each is refused, the
/// message naming the value and the path to it in the document
/// (`at ['a'][0]: ...`).
///
/// `.model` renders a model's JSON form (`model_dump_json`), whose reader is
/// the model itself: every value has to come back as the value that went in.
/// It is `.response` plus two rules the typed reader depends on, identical
/// to `BaseModel._serialize_for_json` so the native and Python writers emit
/// the same bytes: a `timedelta` is its ISO 8601 duration (`P1DT0.000001S`,
/// `PT0S`, `-PT0.000001S`), and `bytes` are their UTF-8 text — bytes that are not UTF-8 are refused
/// with a ValueError, never replaced and never written raw. A dict key is a
/// str here too, like every other mode: the one exception is a top-level key
/// of a field whose reader coerces a key's text back (`dict[int, V]` and the
/// other key types in `coercion.json_key_text`), which the model walk asks
/// for explicitly through `serializeForModelSpelledKeys`.
///
/// In every mode that writes one, a datetime in a `zoneinfo.ZoneInfo` zone
/// is its `isoformat()` followed by the RFC 9557 zone suffix
/// (`2024-11-03T01:30:00-05:00[America/New_York]`), byte for byte what
/// `coercion.format_datetime` writes and `coercion.parse_datetime` reads back.
/// A zone that text cannot carry is refused with a ValueError instead of
/// being written as a fixed offset: a datetime or time whose tzinfo is
/// neither `datetime.timezone` nor `ZoneInfo`, and a time in a ZoneInfo zone
/// (a time has no date, so the zone has no offset at it).
///
/// In every mode that writes one, an `ipaddress` address, network or
/// interface is its `str` (`10.1.2.3/24` for an interface, prefix kept),
/// which the class's own constructor reads back as the same value; a bind
/// parameter refuses it by name like every non-JSON value.
///
/// In every mode that writes one, a `frozendict` is a JSON object, written as
/// a dict holding the same items is: a response body and a template's
/// `tojson` give a reader its items, and a model's JSON form is read back by
/// the field's own `frozendict[K, V]` reader, the same arrangement a tuple has
/// with its array. A bind parameter refuses it by name like every non-JSON
/// value — the stored document reads back as a dict.
///
/// In every mode, a platform model (`BaseModel`) is written as its own JSON
/// form, `model_dump(mode="json")`, which that model reads back; the form is
/// then held to the mode's rules (a bind parameter still refuses a NaN in it).
pub const Mode = enum { response, bind, model };

/// How a document is SPELLED — a dimension the mode does not settle.
///
/// Two callers can want the same POLICY about values JSON has no form for and
/// still want different bytes. The response and parameter paths write the
/// compact, UTF-8 form: no space after a separator, non-ASCII as itself. The
/// template engine's `|tojson` filter writes what `json.dumps` writes with its
/// own defaults, because that is the byte-for-byte output templates have
/// always produced and a template's output IS the product — a chat template
/// renders a tool schema a model was trained to read, and a page embeds a
/// payload a script parses. Nothing about those bytes is an implementation
/// detail the platform gets to re-decide while replacing the writer under
/// them.
///
/// Comptime, so each caller's writer is a separate specialisation and the
/// response path carries no branch for a spelling it never uses.
pub const Style = struct {
    /// Between two array elements, and between two object members.
    item_sep: []const u8 = ",",
    /// Between an object member's key and its value.
    key_sep: []const u8 = ":",
    /// Escape every codepoint outside printable ASCII as `\uXXXX`, the way
    /// `json.dumps(ensure_ascii=True)` does — surrogate pairs included.
    ensure_ascii: bool = false,
};

/// The platform's own spelling: compact, UTF-8, the bare token for a
/// non-finite float.
pub const COMPACT: Style = .{};

/// `json.dumps`'s own defaults, to the byte: `", "` and `": "` separators,
/// `ensure_ascii=True`, `allow_nan=True`.
pub const JSON_MODULE_DEFAULTS: Style = .{
    .item_sep = ", ",
    .key_sep = ": ",
    .ensure_ascii = true,
};

/// The recursion ceiling for a response body. Past it the writer returns
/// false with no exception set and the caller falls back to `json.dumps`.
pub const RESPONSE_MAX_DEPTH: usize = 64;

/// The recursion ceiling for a bind parameter. `json.dumps` accepted anything
/// inside the interpreter's own recursion limit (1000 by default), so this is
/// set well past any document a column holds in practice and is a bound on
/// this writer's stack use, not a shape restriction: 512 frames of this
/// function is a few tens of kilobytes on a worker thread's stack. A document
/// deeper than this is refused by name, never truncated.
pub const BIND_MAX_DEPTH: usize = 512;

/// Native JSON serializer: walks Python object tree via C API,
/// writes JSON directly to a buffer with SIMD string escape scanning.
/// No Python json module involved — pure Zig serialization.
/// Per-thread serialization scratch, retained between calls.
///
/// Serializing a large body used to malloc AND free one oversized block per
/// call. Under the native server that is once per request from every worker
/// thread simultaneously, so the cost showed up as throughput that DEGRADED as
/// worker count grew — allocator contention, not a constant per-request cost.
/// Each thread now keeps its grown buffer and reuses it, so the steady state
/// performs zero allocator work no matter how many workers are running.
///
/// Retention is capped: a one-off huge payload is freed rather than pinned for
/// the thread's lifetime (same discipline as the server's `retain_with_limit`
/// request arena). `busy` guards re-entrancy — a `__json__`/`__str__` hook can
/// call back into json_dumps on this same thread, and the nested call must not
/// scribble on the outer call's buffer, so it falls back to a private one.
const JSON_SCRATCH_RETAIN_MAX: usize = 1 << 20; // 1 MiB
threadlocal var json_scratch: []u8 = &.{};
threadlocal var json_scratch_busy: bool = false;
pub fn py_json_dumps(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &obj) == 0) return null;

    // Start with this thread's retained scratch (or a 4KB stack buffer on the
    // first call / a re-entrant one), grow to heap if needed.
    // bounded: the first 4 KB of the serialisation; jsonWrite grows to a heap buffer sized from
    // the document when the document is larger, which is what heap_buf below holds.
    var stack_buf: [4096]u8 = undefined;
    var heap_buf: ?[]u8 = null;
    defer if (heap_buf) |hb| std.heap.c_allocator.free(hb);

    const owns_scratch = !json_scratch_busy;
    if (owns_scratch) json_scratch_busy = true;
    defer if (owns_scratch) {
        json_scratch_busy = false;
    };

    var buf: []u8 = if (owns_scratch and json_scratch.len >= stack_buf.len) json_scratch else &stack_buf;
    var pos: usize = 0;

    const ok = jsonSerialize(obj, &buf, &pos, &heap_buf, 0);

    // Adopt whatever the serializer grew into as this thread's scratch, so the
    // next call of the same shape starts pre-sized and allocates nothing. Only
    // the owner may adopt (a nested call must leave the outer buffer alone).
    if (owns_scratch) {
        if (heap_buf) |grown| {
            if (grown.len <= JSON_SCRATCH_RETAIN_MAX) {
                if (json_scratch.len > 0) std.heap.c_allocator.free(json_scratch);
                json_scratch = grown;
                heap_buf = null; // now owned by the thread, not this call
            }
        }
    }

    if (ok) return py.newBytes(buf[0..pos]);

    // The serializer stopped for a reason it already named: a TypeError for an
    // un-serialisable value, a UnicodeEncodeError for a lone surrogate. Hand
    // that to the caller. Re-entering Python with it still set is what turned a
    // surrogate in a response body into `SystemError: <built-in function
    // __import__> returned a result with an exception set` — and only when
    // `json` was already in sys.modules, so the exception type a caller saw
    // depended on process history.
    if (c.PyErr_Occurred() != null) return null;

    // No pending exception: the recursion guard fired (a self-referential
    // structure) or a buffer grow failed. json.dumps names the first of those
    // precisely — "Circular reference detected" — so let it.
    return jsonDumpsFallback(obj);
}

/// `json_dumps_bind(obj) -> bytes`: the JSON document a json/jsonb query
/// parameter is bound as, by the bind-mode rules (`Mode.bind`) — a value that
/// is not one of JSON's own, a non-finite float, a non-str key (TypeError) or
/// a nesting past `BIND_MAX_DEPTH` is refused naming the value and where it
/// sits. Every JSON store the platform writes goes through these rules. For the paths that write a JSON column
/// without a bind parameter (COPY), so a row they write holds the document a
/// bind would have sent, or is refused the way a bind is.
pub fn py_json_dumps_bind(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &obj) == 0) return null;
    // bounded: the first 4 KB of the document; the writer grows to a heap buffer sized from the
    // document past that, which heap_buf holds.
    var stack_buf: [4096]u8 = undefined;
    var buf: []u8 = &stack_buf;
    var heap_buf: ?[]u8 = null;
    defer if (heap_buf) |hb| freeGrown(hb);
    var pos: usize = 0;
    // checked: PyArg_ParseTuple's "O" stores a borrowed, non-null object on success.
    if (!serializeForBind(obj.?, &buf, &pos, &heap_buf)) {
        if (c.PyErr_Occurred() == null) py.setValueError("the value has no JSON form", .{});
        return null;
    }
    return py.newBytes(buf[0..pos]);
}

/// Serialize a Python object as a JSON response body: the writer
/// `json_dumps_native` runs, with `json.dumps` behind it for the shapes it
/// stops on.
pub fn jsonSerialize(obj: ?*c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    return serializeMode(.response, COMPACT, obj, buf, pos, heap_buf, depth);
}

/// Serialize a Python object the way a template's `|tojson` filter needs it:
/// the response path's policy about un-nameable values, `json.dumps`'s own
/// spelling of the ones it can name.
///
/// Returns false when it cannot answer — a value with no JSON form, a lone
/// surrogate no UTF-8 encoder will take, a document deeper than the ceiling.
/// The filter falls back to `json.dumps` for those so the refusal a template
/// sees is the same refusal it has always seen, named by the same exception.
pub fn serializeForTemplate(obj: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    return serializeMode(.response, JSON_MODULE_DEFAULTS, obj, buf, pos, heap_buf, 0);
}

/// Serialize a Python object as a json/jsonb query PARAMETER, writing the
/// document into the caller's buffer at `pos`.
///
/// Returns false with a Python exception already set for every value it
/// refuses, so the caller reports the parameter's index and never sends a
/// document PostgreSQL would reject or, worse, accept with a value the caller
/// did not pass.
pub fn serializeForBind(obj: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    return serializeMode(.bind, COMPACT, obj, buf, pos, heap_buf, 0);
}

/// Serialize one field value of a model's JSON form (see `Mode.model`).
/// Returns false with a Python exception set for a value it refuses.
pub fn serializeForModel(obj: ?*c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    return serializeMode(.model, COMPACT, obj, buf, pos, heap_buf, depth);
}

/// Serialize the value of a model field whose reader turns a dict key's text
/// back into its key type — a `dict[int, V]`, `dict[float, V]`,
/// `dict[bool, V]`, `dict[Decimal, V]` or `dict[UUID, V]` field, which the
/// compiled spec states as a coerced field with no exact class. Its top-level
/// keys may be spelled as their text (`jsonWriteScalarKey`); a None key, and
/// every non-str key below the top level, is refused like everywhere else.
/// Anything that is not a dict (None on an Optional field) is written by the
/// plain model mode.
pub fn serializeForModelSpelledKeys(obj: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    // A `frozendict[K, V]` field spells its keys exactly as a `dict[K, V]`
    // field does; its reader restores the frozendict.
    if (!py.isAnyDict(obj)) return serializeForModel(obj, buf, pos, heap_buf, depth);
    if (depth > RESPONSE_MAX_DEPTH) return false;
    if (!jsonWriteByte(buf, pos, heap_buf, '{')) return false;
    // Walked under the dict's critical section with each key and value held:
    // see the dict branch of `serializeMode`.
    var items = py.DictItems.init(obj);
    items.begin();
    defer items.end();
    var first = true;
    while (items.next()) |item| {
        if (!first and !jsonWriteByte(buf, pos, heap_buf, ',')) return false;
        first = false;
        const k = item.key;
        if (c.PyUnicode_Check(k) != 0) {
            var klen: c.Py_ssize_t = 0;
            const kptr = c.PyUnicode_AsUTF8AndSize(k, &klen) orelse return false;
            if (!jsonWriteString(buf, pos, heap_buf, kptr[0..@intCast(klen)])) return false;
        } else if (!jsonWriteScalarKey(COMPACT, k, buf, pos, heap_buf)) {
            return false;
        }
        if (!jsonWriteByte(buf, pos, heap_buf, ':')) return false;
        if (!serializeMode(.model, COMPACT, item.value, buf, pos, heap_buf, depth + 1)) return false;
    }
    return jsonWriteByte(buf, pos, heap_buf, '}');
}

/// Recursively serialize a Python object to JSON in buf[pos..].
/// Returns false if buffer operations fail critically.
fn serializeMode(comptime mode: Mode, comptime style: Style, obj: ?*c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    // Guard against infinite recursion. A body stops silently so the caller
    // can hand the object to json.dumps, which names a circular reference; a
    // parameter has nothing behind it, so it says what it refused.
    const max_depth = comptime if (mode == .bind) BIND_MAX_DEPTH else RESPONSE_MAX_DEPTH;
    if (depth > max_depth) {
        if (mode == .bind) {
            py.setValueError(
                "a JSON parameter nests deeper than the {d} levels this encoder walks",
                .{BIND_MAX_DEPTH},
            );
        }
        return false;
    }
    const o = obj orelse {
        return jsonWrite(buf, pos, heap_buf, "null");
    };

    // None
    if (o == @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct))) {
        return jsonWrite(buf, pos, heap_buf, "null");
    }
    // Bool (check before int — bool is subclass of int in Python)
    if (c.PyBool_Check(o) != 0) {
        return if (o == py.pyTrue()) jsonWrite(buf, pos, heap_buf, "true") else jsonWrite(buf, pos, heap_buf, "false");
    }
    // A stored document is read back untyped, so a parameter takes JSON's own
    // values and nothing else — each of the EXACT type, because a subclass
    // (an IntEnum, a StrEnum, an OrderedDict, a tuple) is read back as its
    // base type and a Decimal, a datetime, a UUID or a set would be read back
    // as its text or as a list. Every other value is refused here by name,
    // before any byte of it is written; the branches below that widen such a
    // value serve the response and model writers only.
    if (mode == .bind and !isExactJsonValueType(o)) {
        // A platform model is its own JSON form (`model_dump(mode="json")`),
        // as in every mode; that form is then held to this mode's rules, so a
        // NaN inside it is refused like any other.
        if (isPlatformModel(o)) {
            const dumped = callModelDumpJsonMode(o) orelse return false;
            defer c.Py_DecRef(dumped);
            return serializeMode(mode, style, dumped, buf, pos, heap_buf, depth + 1);
        }
        refuseNonJsonValue(o);
        return false;
    }
    // Int
    if (c.PyLong_Check(o) != 0) {
        const val = c.PyLong_AsLongLong(o);
        if (val == -1 and c.PyErr_Occurred() != null) {
            // Overflow: integer too large for i64, fall back to str()
            c.PyErr_Clear();
            const str_obj = c.PyObject_Str(o) orelse return false;
            defer c.Py_DecRef(str_obj);
            var slen: c.Py_ssize_t = 0;
            const sptr = c.PyUnicode_AsUTF8AndSize(str_obj, &slen) orelse return false;
            // Write raw numeric string (no quotes — it's still a number)
            return jsonWrite(buf, pos, heap_buf, sptr[0..@intCast(slen)]);
        }
        // bounded: the decimal form of an i64 is at most twenty digits and a sign, and bufPrint
        // refuses rather than writing past this.
        var num_buf: [24]u8 = undefined;
        // bounded: an i64 in decimal is at most 21 characters, inside this 24-byte buffer;
        // bufPrint refuses rather than overruns in any case.
        const s = std.mem.print(&num_buf, "{d}", .{val}) catch return false;
        return jsonWrite(buf, pos, heap_buf, s);
    }
    // Float — use Python repr() for shortest exact roundtrip (Ryu algorithm)
    if (c.PyFloat_Check(o) != 0) {
        const val = c.PyFloat_AsDouble(o);
        // Non-finite doubles have no JSON number. A body writes the bare
        // tokens NaN / Infinity / -Infinity — what `json.dumps` writes by
        // default and what `json.loads` and this platform's parser read back
        // as the float that went in, so the value survives its own round
        // trip. `null` would delete it (a NaN measurement reads as a missing
        // one) and a quoted `"NaN"` would hand a reader a str where a float
        // went in; both lose data.
        //
        // A PARAMETER is refused instead. PostgreSQL's json and jsonb cannot
        // hold the tokens and answers `invalid input syntax for type json`,
        // which names neither the parameter nor the key that carried the
        // value; writing `null` here would store a value the caller never
        // passed on a statement that then succeeds. A ValueError that says
        // what went in is the lossless answer.
        if (std.math.isNan(val) or std.math.isInf(val)) {
            if (mode == .bind) {
                py.setValueError(
                    "a JSON parameter holds the float {s}, which has no JSON form",
                    .{if (std.math.isNan(val)) "NaN" else if (val > 0) "Infinity" else "-Infinity"},
                );
                return false;
            }
            return jsonWrite(buf, pos, heap_buf, if (std.math.isNan(val))
                "NaN"
            else if (val > 0) "Infinity" else "-Infinity");
        }
        // Use Python repr for exact roundtrip precision
        const repr_obj = c.PyObject_Repr(o) orelse return false;
        defer c.Py_DecRef(repr_obj);
        var repr_len: c.Py_ssize_t = 0;
        const repr_ptr = c.PyUnicode_AsUTF8AndSize(repr_obj, &repr_len) orelse return false;
        return jsonWrite(buf, pos, heap_buf, repr_ptr[0..@intCast(repr_len)]);
    }
    // String
    if (c.PyUnicode_Check(o) != 0) {
        var str_len: c.Py_ssize_t = 0;
        const str_ptr = c.PyUnicode_AsUTF8AndSize(o, &str_len) orelse return false;
        const str_data = str_ptr[0..@intCast(str_len)];
        return jsonWriteStringStyled(style, buf, pos, heap_buf, str_data);
    }
    // Bytes
    if (c.PyBytes_Check(o) != 0) {
        // A body renders them as the text they spell, which is the best a
        // reader can be given. A PARAMETER never reaches here: bytes are not
        // a JSON value, so the bind gate above refused them — they would read
        // back as a str.
        var str_len: c.Py_ssize_t = 0;
        var str_ptr: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(o, @ptrCast(&str_ptr), &str_len) < 0) return false;
        // checked: the pointer and the length came together out of one PyBytes_AsStringAndSize,
        // whose failure is handled on the line above; a Py_ssize_t length is non-negative.
        const str_data = str_ptr[0..@intCast(str_len)];
        // Bytes are written as the UTF-8 text they spell, which is what a
        // reader decodes them back to. Bytes that are not UTF-8 have no such
        // text: writing them raw makes the whole document invalid UTF-8 — a
        // body no reader can parse, after the 200 — and replacing them would
        // hand back different bytes, so every mode refuses them by name.
        if (!std.unicode.utf8ValidateSlice(str_data)) {
            py.setValueError("bytes that are not UTF-8 have no JSON form", .{});
            return false;
        }
        return jsonWriteStringStyled(style, buf, pos, heap_buf, str_data);
    }
    // Dict, and a frozendict (PEP 814 — not a dict subclass, so `PyDict_Check`
    // is false for it): both are a JSON object, the one shape a mapping has.
    // JSON has no immutability, so a frozendict is written exactly as a dict
    // with the same items is, and a reader that wants one back is typed
    // (`frozendict[K, V]`), as a tuple's is. A PARAMETER never reaches here
    // with one: the bind gate above refused it, because a stored document
    // reads back untyped, as a dict.
    if (py.isAnyDict(o)) {
        if (!jsonWriteByte(buf, pos, heap_buf, '{')) return false;
        // Every dict this writer meets — a response body, a jsonb parameter,
        // a model's JSON field, a cached object's state — may be one another
        // thread writes, and the walk runs Python between steps (a nested
        // value's `isoformat`, `__str__`, a `default=` hook). So it holds the
        // dict's critical section for the whole walk — one begin and one end
        // per dict, an uncontended pair of atomic operations on a dict this
        // thread owns — and a strong reference to each key and value for its
        // step: `locateBindRefusal` below reads the key AFTER the recursion,
        // which is exactly the Python that could have deleted its entry. An
        // exact frozendict, which cannot change, takes no section.
        var items = py.DictItems.init(o);
        items.begin();
        defer items.end();
        var first = true;
        while (items.next()) |item| {
            const key = item.key;
            if (!first) {
                if (!jsonWrite(buf, pos, heap_buf, style.item_sep)) return false;
            }
            first = false;
            // A JSON object key is a string. A str key is written as itself.
            // Any other key would be written as its text and read back as that
            // text — {1: "a"} comes back {"1": "a"}, a None key comes back
            // "null" — so every mode refuses it by name here. The one reader
            // that turns the text back into the key is a model field typed
            // `dict[int, V]` (and the other coerced key types), and only for
            // its top-level keys; the model walk asks for that explicitly
            // (`serializeForModelSpelledKeys`), never this generic branch.
            if (c.PyUnicode_Check(key) != 0) {
                var klen: c.Py_ssize_t = 0;
                const kptr = c.PyUnicode_AsUTF8AndSize(key, &klen) orelse return false;
                if (!jsonWriteStringStyled(style, buf, pos, heap_buf, kptr[0..@intCast(klen)])) return false;
            } else {
                refuseNonStrKey(mode, key);
                return false;
            }
            if (!jsonWrite(buf, pos, heap_buf, style.key_sep)) return false;
            if (!serializeMode(mode, style, item.value, buf, pos, heap_buf, depth + 1)) {
                if (mode == .bind) locateBindRefusal(key, 0);
                return false;
            }
        }
        return jsonWriteByte(buf, pos, heap_buf, '}');
    }
    // List/Tuple
    if (c.PyList_Check(o) != 0 or c.PyTuple_Check(o) != 0) {
        if (!jsonWriteByte(buf, pos, heap_buf, '[')) return false;
        // PySequence_Size returns -1 and sets an exception when the object
        // refuses to report a length. Casting that straight into a usize made
        // the loop below run 1.8e19 times under ReleaseFast and panic under a
        // safety build — on the path that serialises every JSON response. The
        // type checks above pass for a list or tuple SUBCLASS whose __len__ is
        // Python code, so "it was checked to be a list" does not make the call
        // infallible. An empty array is the honest rendering of a sequence
        // that will not say how long it is.
        const raw_size = c.PySequence_Size(o);
        if (raw_size < 0) c.PyErr_Clear();
        // bounded: @max with 0 is non-negative, and a non-negative Py_ssize_t
        // is a usize on every target this builds for.
        const size: usize = @intCast(@max(raw_size, 0));
        // A LIST can change length while it is written: another thread holds
        // it, or a value's own `__str__` / `default=` hook (Python this walk
        // runs) appends to or truncates it. The length above is a snapshot.
        // Each item is read as a strong reference under the list's lock
        // (`PySequence_GetItem`), so nothing read is freed under the writer;
        // a list that SHRANK answers the read past its new end with an
        // IndexError, and that used to be written as `null` with the error
        // left pending — an item the caller never had, put in the document
        // in place of the one it lost. A changed size is now refused by name,
        // in either direction. No critical section is held across the walk:
        // it is suspended whenever the walk blocks — a nested dict whose lock
        // another thread holds, Python that waits — so it could not promise
        // the snapshot, and the size check is what does.
        const is_list = c.PyList_Check(o) != 0;
        for (0..size) |i| {
            if (i > 0) {
                if (!jsonWrite(buf, pos, heap_buf, style.item_sep)) return false;
            }
            // checked: the loop index is below the sequence length read from the same object, which is
            // already a Py_ssize_t.
            const item = c.PySequence_GetItem(o, @intCast(i)) orelse {
                if (is_list and c.PyErr_ExceptionMatches(c.PyExc_IndexError) != 0) {
                    c.PyErr_Clear();
                    py.setListResized("JSON serialization", size);
                }
                if (mode == .bind) locateBindRefusal(null, i);
                return false;
            };
            defer c.Py_DecRef(item);
            if (!serializeMode(mode, style, item, buf, pos, heap_buf, depth + 1)) {
                if (mode == .bind) locateBindRefusal(null, i);
                return false;
            }
        }
        // An EXACT list's length is its storage; a subclass's came from its
        // own `__len__`, which may legitimately disagree with the storage, and
        // is not asked twice.
        if (c.PyList_CheckExact(o) != 0 and c.PyList_Size(o) != raw_size) {
            py.setListResized("JSON serialization", size);
            return false;
        }
        return jsonWriteByte(buf, pos, heap_buf, ']');
    }
    // Set / frozenset → a JSON array, the only JSON shape a set has. Without
    // this branch a set fell through to str(), which renders `{'a', 'b'}` —
    // not an array and not parseable. The order is the set's own iteration
    // order, which is also what the Python path's `list(value)` hands the
    // serializer from the same object, so the two agree element for element.
    if (c.PyAnySet_Check(o)) {
        if (!jsonWriteByte(buf, pos, heap_buf, '[')) return false;
        const iter = c.PyObject_GetIter(o) orelse {
            c.PyErr_Clear();
            return false;
        };
        defer c.Py_DecRef(iter);
        var first = true;
        while (c.PyIter_Next(iter)) |item| {
            defer c.Py_DecRef(item);
            if (!first and !jsonWrite(buf, pos, heap_buf, style.item_sep)) return false;
            first = false;
            if (!serializeMode(mode, style, item, buf, pos, heap_buf, depth + 1)) return false;
        }
        if (c.PyErr_Occurred() != null) {
            c.PyErr_Clear();
            return false;
        }
        return jsonWriteByte(buf, pos, heap_buf, ']');
    }
    // A model's timedelta is its ISO 8601 duration, which the model reads back
    // as the same timedelta. The other modes leave it to the fallback below.
    if (mode == .model and time_ops.isTimedelta(o)) {
        // bounded: DURATION_MAX holds the widest duration a timedelta has.
        var dbuf: [time_ops.DURATION_MAX]u8 = undefined;
        return jsonWriteStringStyled(style, buf, pos, heap_buf, time_ops.timedeltaIsoDuration(o, &dbuf));
    }
    // datetime / date / time → ISO 8601. isoformat() uses the 'T' separator
    // and omits the fractional-seconds part when the microsecond is zero,
    // unlike str() which uses a space separator. Full microsecond precision is
    // preserved (no truncation / data loss).
    //
    // Every protocol question below is asked ONCE, by the interned name
    // (`names.zig`), and the answer kept: it used to be asked twice per value
    // — `HasAttrString` then `GetAttrString` — each time by a string built
    // from the C literal, which misses the type attribute cache and walks the
    // MRO the slow way that the free-threaded build serialises.
    //
    // An EXACT datetime, date or time is written here without calling it
    // (`time_ops.isoformatNative`): `isoformat()` formats through libc
    // `sprintf`, which takes the process-wide locale lock per number, and
    // asks an aware value's tzinfo for its offset by a name built per call.
    if (time_ops.isExactIsoType(o)) {
        const zone = isoZone(o);
        if (zone == .refused) return false;
        // bounded: ISOFORMAT_MAX is the widest isoformat() text of an exact
        // datetime, date or time, which is all isoformatNative writes.
        var iso_buf: [time_ops.ISOFORMAT_MAX]u8 = undefined;
        if (time_ops.isoformatNative(o, &iso_buf)) |iso| {
            // A datetime in a ZoneInfo zone: the offset keeps the instant, the
            // RFC 9557 suffix keeps the zone (see `Mode`).
            if (zone == .zoned) return writeZonedIso(style, iso, zone.zoned, buf, pos, heap_buf);
            return jsonWriteStringStyled(style, buf, pos, heap_buf, iso);
        }
        // Declined: the tzinfo raised or answered out of range. The method
        // path below asks the value itself, so the refusal is the one it was.
    }
    // An `ipaddress` address, network or interface is its str in every mode
    // that writes one (a parameter refused it at the bind gate above), which
    // the class's own constructor reads back as the same value, prefix kept.
    // Asked by the pinned classes, after the exact-datetime fast path and
    // before any attribute probe below: the `__dict__` fallback would
    // otherwise take a network or an interface (each keeps computed
    // properties in an instance dict) and render its internal attributes,
    // and refuse an address, which has no dict.
    if (isInstanceOfTable(&IPADDRESS_TYPES, &ipaddress_types, o)) {
        return writeStr(style, o, buf, pos, heap_buf);
    }
    if (optionalAttr(o, pynames.get(.isoformat))) |iso_method| {
        defer c.Py_DecRef(iso_method);
        const zone = isoZone(o);
        if (zone == .refused) return false;
        const iso_obj = c.PyObject_CallNoArgs(iso_method) orelse {
            c.PyErr_Clear();
            return jsonSerializeFallback(style, o, buf, pos, heap_buf);
        };
        defer c.Py_DecRef(iso_obj);
        if (c.PyUnicode_Check(iso_obj) != 0) {
            var iso_len: c.Py_ssize_t = 0;
            const iso_ptr = c.PyUnicode_AsUTF8AndSize(iso_obj, &iso_len) orelse return false;
            // checked: the pointer and the length came together out of one
            // PyUnicode_AsUTF8AndSize, whose failure is handled on the line above.
            const iso = iso_ptr[0..@intCast(iso_len)];
            if (zone == .zoned) return writeZonedIso(style, iso, zone.zoned, buf, pos, heap_buf);
            return jsonWriteStringStyled(style, buf, pos, heap_buf, iso);
        }
        return jsonSerializeFallback(style, o, buf, pos, heap_buf);
    }
    // Enum instance detection: enum.Enum subclasses expose `_value_` as an
    // instance attribute holding the underlying scalar (str/int/etc.).
    // Without this, Color.RED would fall through to PyObject_Str and
    // serialize as "Color.RED" instead of the intended "red" value.
    // Framework correctness: every API returning a model with an enum
    // field now JSON-serializes the enum's value correctly. Asked as an
    // attribute so the MRO is walked, matching isinstance.
    if (optionalAttr(o, pynames.get(._value_))) |val_obj| {
        defer c.Py_DecRef(val_obj);
        return serializeMode(mode, style, val_obj, buf, pos, heap_buf, depth + 1);
    }
    // model_dump() protocol: dataclasses, SessionUser, Pydantic models, etc.
    // Call model_dump() → dict, then recursively serialize the result.
    //
    // A class that defines it is asked through `PyObject_VectorcallMethod`,
    // which resolves the method without building a bound method: the bound
    // method held a reference on the class's shared function, and every
    // thread's release of it queued on that function's shared count (the
    // protocol ran at 9 % of control across twenty-four threads). The class
    // is only PROBED here, and the probe's answer is kept per thread
    // (`classDefinesModelDump`): even a probe takes and drops a reference on
    // the function it finds. An object that answers it any other way — an
    // instance attribute, `__getattr__` — is asked the ordinary way below.
    const class_dumps = classDefinesModelDump(c.Py_TYPE(o));
    const instance_dump: ?*c.PyObject = if (class_dumps) null else optionalAttr(o, pynames.get(.model_dump));
    defer if (instance_dump) |method| c.Py_DecRef(method);
    if (class_dumps or instance_dump != null) {
        // A platform model, in every mode, is ITS JSON form,
        // `model_dump(mode="json")` — the one `BaseModel._serialize_for_json`
        // writes for it — which applies that model's own field rules: a
        // `dict[int, V]` field's keys spelled, a datetime's zone named, an
        // `exclude=True` field withheld. Its plain `model_dump()` would hand
        // this walk Python values with no field types left, and a spelled key
        // would be refused. (A bind parameter's model is answered in the
        // bind gate above.)
        if (isPlatformModel(o)) {
            const dumped = callModelDumpJsonMode(o) orelse return false;
            defer c.Py_DecRef(dumped);
            return serializeMode(mode, style, dumped, buf, pos, heap_buf, depth + 1);
        }
        // bounded: the one positional argument, the receiver.
        const argv = [_]?*c.PyObject{o};
        const called = if (instance_dump) |method|
            c.PyObject_CallNoArgs(method)
        else
            c.PyObject_VectorcallMethod(pynames.get(.model_dump), @ptrCast(&argv), 1, null);
        const result = called orelse {
            c.PyErr_Clear();
            return jsonSerializeFallback(style, o, buf, pos, heap_buf);
        };
        defer c.Py_DecRef(result);
        return serializeMode(mode, style, result, buf, pos, heap_buf, depth + 1);
    }
    // __dict__ fallback: plain objects with instance attributes (e.g. slotless classes).
    // Slots-based dataclasses won't have __dict__, so this only catches non-slotted objects.
    if (optionalAttr(o, pynames.get(.__dict__))) |dict_obj| {
        defer c.Py_DecRef(dict_obj);
        if (c.PyDict_Check(dict_obj) != 0) {
            return serializeMode(mode, style, dict_obj, buf, pos, heap_buf, depth + 1);
        }
    }
    // Final fallback: call str() and serialize as string
    return jsonSerializeFallback(style, o, buf, pos, heap_buf);
}

/// The two scalar types the platform stores and reads back as text and that
/// have exactly one canonical spelling. `Decimal` is what the NUMERIC columns
/// hydrate to, and db.zig's own JSON renderer writes that canonical decimal
/// string, so the two paths produce the same bytes for the same row. `UUID` is
/// the same story for the uuid columns. Both are named here rather than
/// reached by accident through `str()`.
const TypeRef = struct { module: [*:0]const u8, attr: [*:0]const u8 };

// bounded: the two type names written out immediately below, a compile-time table.
const TEXT_SCALAR_TYPES = [_]TypeRef{
    .{ .module = "decimal", .attr = "Decimal" },
    .{ .module = "uuid", .attr = "UUID" },
};

/// The `ipaddress` classes; their JSON form in every mode that writes one is
/// their `str` (see `Mode`). The interface classes subclass the address
/// classes and so are covered by them.
// bounded: the four type names written out immediately below, a compile-time table.
const IPADDRESS_TYPES = [_]TypeRef{
    .{ .module = "ipaddress", .attr = "IPv4Address" },
    .{ .module = "ipaddress", .attr = "IPv6Address" },
    .{ .module = "ipaddress", .attr = "IPv4Network" },
    .{ .module = "ipaddress", .attr = "IPv6Network" },
};
var ipaddress_types: [IPADDRESS_TYPES.len]std.atomic.Value(usize) =
    @splat(std.atomic.Value(usize).init(0));

/// The tzinfo class whose datetimes carry an RFC 9557 zone suffix.
// bounded: the one type name written out immediately below, a compile-time table.
const ZONEINFO_TYPES = [_]TypeRef{
    .{ .module = "zoneinfo", .attr = "ZoneInfo" },
};
var zoneinfo_types: [ZONEINFO_TYPES.len]std.atomic.Value(usize) =
    @splat(std.atomic.Value(usize).init(0));

/// The platform's model base class, whose instances a model's JSON form
/// writes as their own JSON form.
// bounded: the one type name written out immediately below, a compile-time table.
const BASE_MODEL_TYPES = [_]TypeRef{
    .{ .module = "hyperdjango.validation.core.model", .attr = "BaseModel" },
};
var base_model_types: [BASE_MODEL_TYPES.len]std.atomic.Value(usize) =
    @splat(std.atomic.Value(usize).init(0));

/// Whether `o` is an instance of the platform's model base class.
pub fn isPlatformModel(o: *c.PyObject) bool {
    return isInstanceOfTable(&BASE_MODEL_TYPES, &base_model_types, o);
}

/// `o.model_dump(mode="json")` — a new reference, or null with the model's
/// own exception set (a value with no JSON form is refused by name there).
///
/// One vectorcall by the interned method name with the pinned `("mode",)`
/// keyword tuple: no bound method, no argument tuple, no keyword dict, and no
/// name or value string built for the call.
fn callModelDumpJsonMode(o: *c.PyObject) ?*c.PyObject {
    // bounded: self and the one keyword value, the vectorcall's whole argument vector.
    const argv = [_]?*c.PyObject{ o, pynames.get(.json) };
    return c.PyObject_VectorcallMethod(pynames.get(.model_dump), @ptrCast(&argv), 1, pynames.modeKwnames());
}

/// How a datetime or time's zone is written, decided before any text is made.
const IsoZone = union(enum) {
    /// Refused, with the exception set.
    refused,
    /// Naive, or a fixed offset: `isoformat()`'s text is the whole value.
    plain,
    /// A datetime in a ZoneInfo zone, whose key follows its offset.
    zoned: *c.PyObject,
};

/// A zone that `isoformat()` cannot carry is refused before any text is made:
/// a time in a ZoneInfo zone (no date, so no offset — the zone would vanish)
/// and a datetime or time whose tzinfo is neither `datetime.timezone` nor
/// `ZoneInfo` (written as a fixed offset, read back as a different tzinfo).
/// `coercion.format_datetime` / `format_time` (`py_iso_text` below) refuse the
/// same values with the same text.
fn isoZone(o: *c.PyObject) IsoZone {
    if (time_ops.awareDatetimeTzinfo(o)) |tz| {
        if (time_ops.isFixedOffsetZone(tz)) return .plain;
        if (!isInstanceOfTable(&ZONEINFO_TYPES, &zoneinfo_types, tz)) {
            refuseForeignZone("datetime", tz);
            return .refused;
        }
        return .{ .zoned = tz };
    }
    if (time_ops.awareTimeTzinfo(o)) |tz| {
        if (time_ops.isFixedOffsetZone(tz)) return .plain;
        if (isInstanceOfTable(&ZONEINFO_TYPES, &zoneinfo_types, tz)) {
            c.PyErr_SetString(c.PyExc_ValueError, ZONED_TIME_MESSAGE);
        } else {
            refuseForeignZone("time", tz);
        }
        return .refused;
    }
    return .plain;
}

/// One remembered answer to "does this class define `model_dump`".
const DumpProbe = struct {
    type_addr: usize = 0,
    version: u32 = 0,
    defines: bool = false,
};

/// Probe slots per thread: a response walks a handful of model classes, and a
/// collision costs one re-probe, never a wrong answer.
const DUMP_PROBE_SLOTS: usize = 64;

// bounded: DUMP_PROBE_SLOTS entries, indexed only through a mask of that size.
threadlocal var dump_probes: [DUMP_PROBE_SLOTS]DumpProbe = @splat(.{});

/// Whether `tp` (through its MRO) defines `model_dump`, answered from this
/// thread's own table keyed on the class and its version tag.
///
/// Finding the function on the class — `_PyType_Lookup`, or any attribute
/// read — takes a reference on it and drops it, and the function is one
/// object every thread dumping that class shares: the probe alone held the
/// protocol at a fifth of the machine's control across twenty-four threads.
/// The version tag is the interpreter's own "this class has not changed"
/// stamp (it is what keys the type attribute cache): any change to the class
/// or a base assigns a new one, so a remembered answer is never stale, and a
/// class without a tag is asked every time. Per thread, so nothing here is
/// shared; the answer is a bool, so nothing is held.
fn classDefinesModelDump(tp: *c.PyTypeObject) bool {
    const version = @atomicLoad(u32, @as(*const u32, @ptrCast(&tp.tp_version_tag)), .acquire);
    const addr = @intFromPtr(tp);
    const slot = &dump_probes[(addr >> 4) & (DUMP_PROBE_SLOTS - 1)];
    if (version != 0 and slot.type_addr == addr and slot.version == version) return slot.defines;
    const defines = c._PyType_Lookup(tp, pynames.get(.model_dump)) != null;
    // Remembered under the version read BEFORE the lookup: a class changed
    // while it was being asked carries a newer tag, and the next call asks again.
    if (version != 0) slot.* = .{ .type_addr = addr, .version = version, .defines = defines };
    return defines;
}

/// `o.<name>` when `o` has it: a new reference. Null when it has none, AND
/// when asking raised — the protocol questions the writer asks are "does this
/// value take part in protocol X", and a value whose lookup raises does not;
/// the writer goes on to its next question, as `HasAttrString` did.
fn optionalAttr(o: *c.PyObject, name: *c.PyObject) ?*c.PyObject {
    var found: ?*c.PyObject = null;
    if (c.PyObject_GetOptionalAttr(o, name, &found) < 0) {
        c.PyErr_Clear();
        return null;
    }
    return found;
}

/// The refusal for a time in a ZoneInfo zone, from this writer and from
/// `coercion.format_time` alike.
const ZONED_TIME_MESSAGE: [*:0]const u8 = "a time in a ZoneInfo zone has no UTC offset without a date, so its zone " ++
    "cannot be written; use a datetime, or a fixed-offset datetime.timezone";

/// Refuse a `what` ("datetime" or "time") whose tzinfo is neither
/// `datetime.timezone` nor `ZoneInfo`, from this writer and from the
/// `coercion` formatters alike. The interpreter formats it, so the class name
/// has no length ceiling.
fn refuseForeignZone(comptime what: []const u8, tz: *c.PyObject) void {
    const remedy = if (comptime std.mem.eql(u8, what, "datetime"))
        "convert it to a zoneinfo.ZoneInfo (or a fixed-offset datetime.timezone)"
    else
        "give it a fixed-offset datetime.timezone";
    _ = c.PyErr_Format(
        c.PyExc_ValueError,
        "a " ++ what ++ " whose tzinfo is %s has no zone name the platform reads back; " ++ remedy,
        py.typeShortNameZ(tz),
    );
}

/// Write `<iso>[<zone key>]` as one JSON string — `coercion.format_datetime`'s
/// bytes. A ZoneInfo built from a file has no key and so no name to write: it
/// is refused with the Python writer's ValueError rather than written as a
/// fixed offset. The text is assembled in an allocation sized from both parts,
/// so neither has a length ceiling here.
fn writeZonedIso(comptime style: Style, iso: []const u8, tz: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    const key = c.PyObject_GetAttr(tz, pynames.get(.key)) orelse return false;
    defer c.Py_DecRef(key);
    if (c.PyUnicode_Check(key) == 0) {
        py.setValueError("a datetime whose ZoneInfo has no key (it was built from a file) has no zone name to write", .{});
        return false;
    }
    var klen: c.Py_ssize_t = 0;
    const kptr = c.PyUnicode_AsUTF8AndSize(key, &klen) orelse return false;
    // checked: the pointer and the length came together out of one
    // PyUnicode_AsUTF8AndSize, whose failure is handled on the line above.
    const key_text = kptr[0..@intCast(klen)];
    const text = std.heap.c_allocator.alloc(u8, iso.len + key_text.len + 2) catch {
        _ = c.PyErr_NoMemory();
        return false;
    };
    defer std.heap.c_allocator.free(text);
    @memcpy(text[0..iso.len], iso);
    text[iso.len] = '[';
    @memcpy(text[iso.len + 1 ..][0..key_text.len], key_text);
    text[text.len - 1] = ']';
    return jsonWriteStringStyled(style, buf, pos, heap_buf, text);
}

/// `value.isoformat()` as a str: written here for an exact `datetime`, `date`
/// or `time` (`time_ops.isoformatNative`), asked of the value itself for a
/// subclass, or when the native writer declines (a tzinfo that raised or
/// answered out of range, whose refusal is then the value's own).
fn isoTextOf(o: *c.PyObject) ?*c.PyObject {
    if (time_ops.isExactIsoType(o)) {
        // bounded: ISOFORMAT_MAX is the widest isoformat() text of an exact
        // datetime, date or time, which is all isoformatNative writes.
        var iso_buf: [time_ops.ISOFORMAT_MAX]u8 = undefined;
        if (time_ops.isoformatNative(o, &iso_buf)) |iso| {
            // checked: iso is a slice of the ISOFORMAT_MAX-byte buffer above.
            return c.PyUnicode_FromStringAndSize(iso.ptr, @intCast(iso.len));
        }
    }
    return c.PyObject_CallMethodNoArgs(o, pynames.get(.isoformat));
}

/// `_iso_text(value)` → str: `coercion.format_datetime` for a datetime,
/// `coercion.format_time` for a time and `isoformat()` for a date, byte for
/// byte, refusals included — the Python writers' text for every datetime value
/// they put on the wire.
///
/// Why native: `datetime.isoformat` formats every number through libc
/// `sprintf`, which takes the process-wide locale lock, and asks an aware
/// value's tzinfo for its offset by a name it builds per call. Every model
/// written as `model_dump(mode="json")`, every REST field and every fixture
/// formats its timestamps that way, and the JSON writer stopped doing so for
/// the same reason (`isoformatNative`).
///
/// The order of the questions is each Python writer's own, so a value that is
/// wrong twice over is refused for the same reason: a datetime's text is made
/// first and its zone judged after (`format_datetime`), a time's zone is judged
/// before any text is made (`format_time`).
pub fn py_iso_text(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const o = arg orelse return null;
    const kind = time_ops.isoKind(o) orelse {
        _ = c.PyErr_Format(
            c.PyExc_TypeError,
            "expected a datetime, date or time, not %s",
            py.typeShortNameZ(o),
        );
        return null;
    };
    switch (kind) {
        .date => return isoTextOf(o),
        .time => {
            if (time_ops.awareTimeTzinfo(o)) |tz| {
                if (!time_ops.isFixedOffsetZone(tz)) {
                    if (isInstanceOfTable(&ZONEINFO_TYPES, &zoneinfo_types, tz)) {
                        c.PyErr_SetString(c.PyExc_ValueError, ZONED_TIME_MESSAGE);
                    } else {
                        refuseForeignZone("time", tz);
                    }
                    return null;
                }
            }
            return isoTextOf(o);
        },
        .datetime => {
            const text = isoTextOf(o) orelse return null;
            const tz = time_ops.awareDatetimeTzinfo(o) orelse return text;
            if (time_ops.isFixedOffsetZone(tz)) return text;
            defer c.Py_DecRef(text);
            if (!isInstanceOfTable(&ZONEINFO_TYPES, &zoneinfo_types, tz)) {
                refuseForeignZone("datetime", tz);
                return null;
            }
            const key = c.PyObject_GetAttr(tz, pynames.get(.key)) orelse return null;
            defer c.Py_DecRef(key);
            if (py.isNone(key)) {
                c.PyErr_SetString(
                    c.PyExc_ValueError,
                    "a datetime whose ZoneInfo has no key (it was built from a file) has no zone name to write",
                );
                return null;
            }
            // `%S` is str(): the f-string `f"{text}[{key}]"` for str operands.
            return c.PyUnicode_FromFormat("%S[%S]", text, key);
        },
    }
}
/// One resolved type object each, kept for the life of the process. Two threads
/// racing the first resolve both import and one stores a second strong
/// reference to a type that outlives the interpreter's use of it — which costs
/// one leaked reference to a permanent object, and buys a lock-free read.
///
/// The slot holds one of three things: zero, meaning nothing has been resolved
/// yet; `RESOLVE_FAILED`, meaning the resolve was tried and cannot succeed; or
/// a pointer to the type, PINNED before it is published. Pinning is the point
/// of the whole arrangement — the cache removed the import per value but left
/// an `IsInstance` against a shared type object per value, and on the
/// free-threaded build a shared object touched per value is a reference count
/// every worker thread takes turns on.
var text_scalar_types: [TEXT_SCALAR_TYPES.len]std.atomic.Value(usize) =
    @splat(std.atomic.Value(usize).init(0));

/// The slot value that means "asked once, cannot be answered". `decimal` and
/// `uuid` are stdlib modules: if importing one fails, it fails because the
/// interpreter is in a state this code cannot mend, and a resolve retried per
/// VALUE turns one broken import into an import attempt for every value every
/// thread serialises from then on. Not a valid pointer on any target — it is
/// below the first page, which is never mapped.
const RESOLVE_FAILED: usize = 1;

fn isTextScalar(o: *c.PyObject) bool {
    return isInstanceOfTable(&TEXT_SCALAR_TYPES, &text_scalar_types, o);
}

/// Is `o` an instance of any type in `table`, each resolved once into the
/// matching slot of `slots` (see `text_scalar_types` for the slot protocol).
fn isInstanceOfTable(
    comptime table: []const TypeRef,
    slots: *[table.len]std.atomic.Value(usize),
    o: *c.PyObject,
) bool {
    for (table, 0..) |spec, i| {
        const cached = slots[i].load(.acquire);
        if (cached == RESOLVE_FAILED) continue;
        const type_obj: *c.PyObject = if (cached != 0) @ptrFromInt(cached) else blk: {
            // Importing with an exception pending reports the failure against
            // __import__ instead of against the value that caused it. This one
            // is NOT recorded as a permanent failure: nothing was asked.
            if (c.PyErr_Occurred() != null) return false;
            const mod = c.PyImport_ImportModule(spec.module) orelse {
                c.PyErr_Clear();
                slots[i].store(RESOLVE_FAILED, .release);
                continue;
            };
            defer c.Py_DecRef(mod);
            // attr-name: once: the type is resolved a single time per slot and pinned.
            const t = c.PyObject_GetAttrString(mod, spec.attr) orelse {
                c.PyErr_Clear();
                slots[i].store(RESOLVE_FAILED, .release);
                continue;
            };
            lifetime.pin(t);
            slots[i].store(@intFromPtr(t), .release);
            break :blk t;
        };
        const is_inst = c.PyObject_IsInstance(o, type_obj);
        if (is_inst < 0) {
            c.PyErr_Clear();
            continue;
        }
        if (is_inst == 1) return true;
    }
    return false;
}

/// An object no branch above knows how to describe. `str()` was the old
/// answer, which turned an un-serialisable value into a plausible-looking
/// 200: anything with a default __repr__ became "<Foo object at 0x7f…>", a
/// heap address in a response body. json.dumps and this tree's own Python
/// serializer both raise here, with this message.
fn jsonSerializeFallback(comptime style: Style, o: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    if (isTextScalar(o)) return writeStr(style, o, buf, pos, heap_buf);
    setNotSerializable(o);
    return false;
}

/// Write `str(o)` as a JSON string.
fn writeStr(comptime style: Style, o: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    const str_obj = c.PyObject_Str(o) orelse return false;
    defer c.Py_DecRef(str_obj);
    var slen: c.Py_ssize_t = 0;
    const sptr = c.PyUnicode_AsUTF8AndSize(str_obj, &slen) orelse return false;
    return jsonWriteStringStyled(style, buf, pos, heap_buf, sptr[0..@intCast(slen)]);
}

/// `TypeError: Object of type Foo is not JSON serializable` — byte-identical to
/// what json.dumps and `native/_json.py` raise for the same value.
fn setNotSerializable(o: *c.PyObject) void {
    // bounded: a fixed message and a type name; printSentinel refuses rather than writing a partial
    // one, which the caller handles.
    var msg: [256]u8 = undefined;
    const text = std.mem.printSentinel(
        &msg,
        "Object of type {s} is not JSON serializable",
        .{typeShortName(o)},
        0,
    ) catch "Object is not JSON serializable";
    c.PyErr_SetString(c.PyExc_TypeError, text.ptr);
}

/// `type(x).__name__`, which is what both Python serializers name in their
/// message (`py.typeShortName`), so the two messages match byte for byte.
const typeShortName = py.typeShortName;

/// Refuse a dict key that is not a str, for a writer whose reader has no type
/// to turn the key's text back into (`json.dumps` would coerce it). Leaves an
/// exception set; the caller returns false. `.bind` raises ValueError, the one
/// refusal type of a parameter with no JSON form (NaN, bytes, a datetime...),
/// so a store refusing a value refuses every such value alike; `.response`
/// and `.model` keep TypeError, `json.dumps`'s and `model_dump`'s type for a
/// key of the wrong type.
fn refuseNonStrKey(comptime mode: Mode, key: *c.PyObject) void {
    // bounded: a fixed message and a type name; printSentinel refuses rather than writing a partial
    // one, and the fallback names no type.
    var msg: [256]u8 = undefined;
    const text = std.mem.printSentinel(
        &msg,
        "a JSON object key must be str, not {s}: it would read back as its text",
        .{typeShortName(key)},
        0,
    ) catch "a JSON object key must be str: it would read back as its text";
    c.PyErr_SetString(if (mode == .bind) c.PyExc_ValueError else c.PyExc_TypeError, text.ptr);
}

/// Is `o` a value a stored JSON document gives back as itself: an int, a
/// float, a str, a dict or a list of EXACTLY that type (None and bool are
/// answered before this is asked; bool cannot be subclassed). A subclass is
/// not one — the reader builds the base type — and neither is a frozendict,
/// which the reader builds as a dict.
fn isExactJsonValueType(o: *c.PyObject) bool {
    return c.PyLong_CheckExact(o) != 0 or
        c.PyFloat_CheckExact(o) != 0 or
        c.PyUnicode_CheckExact(o) != 0 or
        c.PyDict_CheckExact(o) != 0 or
        c.PyList_CheckExact(o) != 0;
}

/// `type(o).__name__` as a C string (`py.typeShortNameZ`).
const typeShortNameZ = py.typeShortNameZ;

/// Refuse a value that is not one of JSON's own, naming its type and (up to
/// 80 characters of) its repr. Leaves a ValueError set; the caller returns
/// false and each enclosing container adds its step of the path
/// (`locateBindRefusal`).
fn refuseNonJsonValue(o: *c.PyObject) void {
    const msg = c.PyUnicode_FromFormat(
        "%.80R (%s) is not a JSON value and would not read back as itself; store its JSON form explicitly",
        o,
        typeShortNameZ(o),
    ) orelse {
        // The repr itself raised: the type alone names the value.
        c.PyErr_Clear();
        // bounded: a fixed message and a type name; printSentinel refuses rather than writing a partial
        // one, and the fallback names no type.
        var buf: [256]u8 = undefined;
        const text = std.mem.printSentinel(
            &buf,
            "a {s} is not a JSON value and would not read back as itself; store its JSON form explicitly",
            .{typeShortName(o)},
            0,
        ) catch "the value is not a JSON value and would not read back as itself";
        c.PyErr_SetString(c.PyExc_ValueError, text.ptr);
        return;
    };
    defer c.Py_DecRef(msg);
    c.PyErr_SetObject(c.PyExc_ValueError, msg);
}

/// A location longer than this is cut to its innermost part, marked by
/// `LOCATION_ELIDED`: a document nested hundreds of levels deep still gets a
/// refusal a person can read.
const LOCATION_MAX: usize = 400;
const LOCATION_ELIDED = "at ...";

/// Add one step — `[<key repr>]` for a dict member, `[<index>]` for a list
/// element — to the location of the bind refusal that is pending, so the
/// message says where in the document the refused value sits:
/// `at ['items'][2]: Decimal('1.5') (Decimal) is not a JSON value ...`.
/// Only the ValueError / TypeError this writer raised are rewritten; any
/// other pending exception (a lone surrogate's UnicodeEncodeError, a
/// MemoryError) is left exactly as it is.
fn locateBindRefusal(key: ?*c.PyObject, index: usize) void {
    const raised = c.PyErr_GetRaisedException() orelse return;
    const kind: *c.PyObject = @ptrCast(c.Py_TYPE(raised));
    const kind_addr = @intFromPtr(kind);
    if (kind_addr != @intFromPtr(c.PyExc_ValueError) and kind_addr != @intFromPtr(c.PyExc_TypeError)) {
        c.PyErr_SetRaisedException(raised);
        return;
    }
    const text = c.PyObject_Str(raised) orelse {
        c.PyErr_Clear();
        c.PyErr_SetRaisedException(raised);
        return;
    };
    defer c.Py_DecRef(text);
    var tlen: c.Py_ssize_t = 0;
    const tptr = c.PyUnicode_AsUTF8AndSize(text, &tlen) orelse {
        c.PyErr_Clear();
        c.PyErr_SetRaisedException(raised);
        return;
    };
    // checked: PyUnicode_AsUTF8AndSize reports a non-negative length beside the NUL-terminated
    // buffer it returns, and it returned one on the line above.
    const message = tptr[0..@intCast(tlen)];
    if (std.mem.startsWith(u8, message, LOCATION_ELIDED)) {
        c.PyErr_SetRaisedException(raised);
        return;
    }
    const located = std.mem.startsWith(u8, message, "at ");
    // `rest` is a suffix of the NUL-terminated UTF-8 buffer, so it is itself
    // a C string: past "at " when the message already carries a location.
    const rest: [*c]const u8 = if (located) tptr + 3 else tptr;
    const new_msg = if (located and message.len > LOCATION_MAX)
        c.PyUnicode_FromFormat("at ...%s", rest)
    else if (key) |k|
        (if (located) c.PyUnicode_FromFormat("at [%.80R]%s", k, rest) else c.PyUnicode_FromFormat("at [%.80R]: %s", k, rest))
    else if (located)
        c.PyUnicode_FromFormat("at [%zu]%s", index, rest)
    else
        c.PyUnicode_FromFormat("at [%zu]: %s", index, rest);
    const located_msg = new_msg orelse {
        c.PyErr_Clear();
        c.PyErr_SetRaisedException(raised);
        return;
    };
    defer c.Py_DecRef(located_msg);
    c.PyErr_SetObject(kind, located_msg);
    c.Py_DecRef(raised);
}

/// A non-str top-level key of a model field whose reader coerces a key's text
/// back (`serializeForModelSpelledKeys`), spelled as `coercion.json_key_text`
/// spells it: an int as its digits, a bool `true`/`false`, a float its repr
/// (`NaN`/`Infinity`/`-Infinity` for the non-finite ones), a Decimal or UUID
/// its str. The int and float checks are exact: an IntEnum key's text is its
/// repr, which no reader maps back. Any other key — None included, whose
/// text "null" reads back as a str — is refused with the TypeError every
/// other writer raises for a non-str key.
fn jsonWriteScalarKey(comptime style: Style, key: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8) bool {
    if (c.PyBool_Check(key) != 0) {
        return jsonWriteStringStyled(style, buf, pos, heap_buf, if (key == py.pyTrue()) "true" else "false");
    }
    if (c.PyFloat_CheckExact(key) != 0) {
        // A key is a JSON string whatever went in, so a non-finite float key
        // has a spelling that is valid JSON and `json.dumps` picks it:
        // "Infinity", "-Infinity", "NaN". `repr` does not — it answers "inf",
        // "-inf" and "nan" — and this branch used to hand repr's answer
        // straight through on the strength of a comment saying the two agreed.
        // A reader that maps the key back (json.loads does, and so does this
        // module's parser) got a plain string where every other JSON producer
        // gives it the float back.
        //
        // A VALUE is written as the bare token instead, which reads back as
        // the float; a key is a string whatever went in, so the quoted
        // spelling json.dumps uses is the only one it has.
        const val = c.PyFloat_AsDouble(key);
        if (std.math.isNan(val)) return jsonWriteStringStyled(style, buf, pos, heap_buf, "NaN");
        if (std.math.isInf(val)) {
            return jsonWriteStringStyled(style, buf, pos, heap_buf, if (val > 0) "Infinity" else "-Infinity");
        }
        // Finite: repr() is the shortest round-tripping decimal, which is what
        // `json.dumps` writes for a float key too.
        const repr_obj = c.PyObject_Repr(key) orelse return false;
        defer c.Py_DecRef(repr_obj);
        var rlen: c.Py_ssize_t = 0;
        const rptr = c.PyUnicode_AsUTF8AndSize(repr_obj, &rlen) orelse return false;
        return jsonWriteStringStyled(style, buf, pos, heap_buf, rptr[0..@intCast(rlen)]);
    }
    if (c.PyLong_CheckExact(key) != 0) {
        // repr() of an int is its full value at arbitrary precision, which is
        // what `json.dumps` writes for an int key.
        const repr_obj = c.PyObject_Repr(key) orelse return false;
        defer c.Py_DecRef(repr_obj);
        var rlen: c.Py_ssize_t = 0;
        const rptr = c.PyUnicode_AsUTF8AndSize(repr_obj, &rlen) orelse return false;
        return jsonWriteStringStyled(style, buf, pos, heap_buf, rptr[0..@intCast(rlen)]);
    }
    // A Decimal or UUID key is its canonical str, which the key coercer reads back.
    if (isTextScalar(key)) return writeStr(style, key, buf, pos, heap_buf);
    refuseNonStrKey(.model, key);
    return false;
}

/// Write one escaped byte at `buf[pos]`. The caller guarantees 6 bytes of room.
inline fn jsonWriteEscaped(buf: []u8, pos: *usize, ch: u8) void {
    switch (ch) {
        '"', '\\' => {
            buf[pos.*] = '\\';
            buf[pos.* + 1] = ch;
            pos.* += 2;
        },
        '\n' => {
            buf[pos.*] = '\\';
            buf[pos.* + 1] = 'n';
            pos.* += 2;
        },
        '\r' => {
            buf[pos.*] = '\\';
            buf[pos.* + 1] = 'r';
            pos.* += 2;
        },
        '\t' => {
            buf[pos.*] = '\\';
            buf[pos.* + 1] = 't';
            pos.* += 2;
        },
        else => {
            if (ch >= 0x20) {
                buf[pos.*] = ch;
                pos.* += 1;
            } else {
                // Control chars U+0000-U+001F → \uXXXX (JSON spec)
                const hex = "0123456789abcdef";
                buf[pos.*] = '\\';
                buf[pos.* + 1] = 'u';
                buf[pos.* + 2] = '0';
                buf[pos.* + 3] = '0';
                buf[pos.* + 4] = hex[ch >> 4];
                buf[pos.* + 5] = hex[ch & 0x0f];
                pos.* += 6;
            }
        },
    }
}

/// The string writer this style asks for, chosen at compile time.
///
/// A style that does not escape non-ASCII gets the SIMD writer below
/// unchanged; a style that does gets the scalar one, which has to look at
/// every byte anyway because it decodes UTF-8. Neither carries the other's
/// branch.
inline fn jsonWriteStringStyled(
    comptime style: Style,
    buf: *[]u8,
    pos: *usize,
    heap_buf: *?[]u8,
    str: []const u8,
) bool {
    if (comptime style.ensure_ascii) {
        return jsonWriteStringAscii(buf, pos, heap_buf, str);
    }
    return jsonWriteString(buf, pos, heap_buf, str);
}

/// Write a JSON string escaped exactly the way `json.dumps` escapes it with
/// its default `ensure_ascii=True`.
///
/// `json`'s C encoder keeps a byte only when it is `' ' <= c <= '~'` and is
/// neither a quote nor a backslash (`py_encode_basestring_ascii`), which means
/// DEL is escaped too, and it spells backspace and form feed with their short
/// forms `\b` and `\f` rather than as six-character unicode escapes. A codepoint above
/// the BMP becomes the two escapes of its UTF-16 surrogate pair. Getting any
/// of that wrong would still be valid JSON that parses to the same string —
/// and would still change the bytes of every template that embeds one, which
/// is the thing this writer exists to keep.
///
/// Refuses (false, no exception) on a byte sequence that is not valid UTF-8.
/// Nothing that reaches it through `PyUnicode_AsUTF8AndSize` can be, but a
/// `bytes` object takes this path in `.response` mode and carries whatever it
/// carries; the caller falls back to `json.dumps`, which refuses bytes by
/// name.
///
/// Same loop invariant as the writer below — the initial reserve covers the
/// whole string unescaped plus the closing quote, and every escape branch
/// restores it before writing.
/// One UTF-8 sequence decoded from the front of a byte string.
pub const DecodedCodepoint = struct { cp: u21, len: u3 };

/// The codepoint at the front of `bytes` and the length of its sequence: the
/// lead byte names the length, a sequence that runs past `bytes` is refused,
/// and so is an over-long, surrogate or out-of-range encoding. The one UTF-8
/// decoder the JSON writer and the template engine share.
pub fn decodeUtf8Prefix(bytes: []const u8) !DecodedCodepoint {
    if (bytes.len == 0) return error.Utf8Truncated;
    const len = try std.unicode.utf8ByteSequenceLength(bytes[0]);
    if (len > bytes.len) return error.Utf8Truncated;
    const cp: u21 = switch (len) {
        1 => bytes[0],
        2 => try std.unicode.utf8Decode2(bytes[0..2].*),
        3 => try std.unicode.utf8Decode3(bytes[0..3].*),
        4 => try std.unicode.utf8Decode4(bytes[0..4].*),
        else => return error.Utf8InvalidStartByte,
    };
    return .{ .cp = cp, .len = len };
}

test "decodeUtf8Prefix decodes each length and refuses what utf8Decode refused" {
    try std.testing.expectEqual(DecodedCodepoint{ .cp = 'a', .len = 1 }, try decodeUtf8Prefix("ab"));
    try std.testing.expectEqual(DecodedCodepoint{ .cp = 0xE9, .len = 2 }, try decodeUtf8Prefix("\xc3\xa9"));
    try std.testing.expectEqual(DecodedCodepoint{ .cp = 0x20AC, .len = 3 }, try decodeUtf8Prefix("\xe2\x82\xac!"));
    try std.testing.expectEqual(DecodedCodepoint{ .cp = 0x1F600, .len = 4 }, try decodeUtf8Prefix("\xf0\x9f\x98\x80"));
    try std.testing.expectError(error.Utf8Truncated, decodeUtf8Prefix("\xe2\x82"));
    try std.testing.expectError(error.Utf8Truncated, decodeUtf8Prefix(""));
    try std.testing.expectError(error.Utf8InvalidStartByte, decodeUtf8Prefix("\xff"));
    try std.testing.expectError(error.Utf8OverlongEncoding, decodeUtf8Prefix("\xc0\x80"));
    try std.testing.expectError(error.Utf8EncodesSurrogateHalf, decodeUtf8Prefix("\xed\xa0\x80"));
    try std.testing.expectError(error.Utf8CodepointTooLarge, decodeUtf8Prefix("\xf4\x90\x80\x80"));
}

fn jsonWriteStringAscii(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, str: []const u8) bool {
    if (!jsonEnsureSpace(buf, pos, heap_buf, str.len + 2)) return false;
    buf.*[pos.*] = '"';
    pos.* += 1;

    const hex = "0123456789abcdef";
    var i: usize = 0;
    while (i < str.len) {
        const ch = str[i];
        if (ch >= 0x20 and ch < 0x7f and ch != '"' and ch != '\\') {
            buf.*[pos.*] = ch;
            pos.* += 1;
            i += 1;
            continue;
        }
        if (ch < 0x80) {
            // One byte in, at most six out: `\uXXXX`.
            if (!jsonEnsureSpace(buf, pos, heap_buf, 6 + (str.len - i - 1) + 1)) return false;
            const short: ?u8 = switch (ch) {
                '"' => '"',
                '\\' => '\\',
                0x08 => 'b',
                0x0c => 'f',
                '\n' => 'n',
                '\r' => 'r',
                '\t' => 't',
                else => null,
            };
            if (short) |s| {
                buf.*[pos.*] = '\\';
                buf.*[pos.* + 1] = s;
                pos.* += 2;
            } else {
                buf.*[pos.*] = '\\';
                buf.*[pos.* + 1] = 'u';
                buf.*[pos.* + 2] = '0';
                buf.*[pos.* + 3] = '0';
                buf.*[pos.* + 4] = hex[ch >> 4];
                buf.*[pos.* + 5] = hex[ch & 0x0f];
                pos.* += 6;
            }
            i += 1;
            continue;
        }
        // checked: decodeUtf8Prefix reads only the sequence the lead byte announces, refuses
        // one that runs past the string, and refuses an over-long or out-of-range encoding
        // rather than decoding one.
        const decoded = decodeUtf8Prefix(str[i..]) catch return false;
        const seq_len: usize = decoded.len;
        const cp = decoded.cp;
        // One codepoint out is at most twelve bytes: a surrogate pair.
        if (!jsonEnsureSpace(buf, pos, heap_buf, 12 + (str.len - i - seq_len) + 1)) return false;
        if (cp <= 0xFFFF) {
            // checked: the branch condition is the u16 ceiling, so the cast is exact.
            writeUnicodeEscape(buf.*, pos, @intCast(cp));
        } else {
            // decodeUtf8Prefix refuses anything above the last Unicode codepoint, so
            // `adjusted` stays under a million and each half below lands inside
            // its own surrogate range.
            const adjusted = cp - 0x10000;
            // checked: the high ten bits of a value under a million give the high surrogate,
            // which is inside the u16 this writes.
            writeUnicodeEscape(buf.*, pos, @intCast(0xD800 + (adjusted >> 10)));
            // checked: the low ten bits give the low surrogate, inside the same u16.
            writeUnicodeEscape(buf.*, pos, @intCast(0xDC00 + (adjusted & 0x3FF)));
        }
        i += seq_len;
    }

    buf.*[pos.*] = '"';
    pos.* += 1;
    return true;
}

/// `\uXXXX` for one UTF-16 code unit, lowercase hex, the caller having
/// guaranteed six bytes of room.
inline fn writeUnicodeEscape(buf: []u8, pos: *usize, unit: u16) void {
    const hex = "0123456789abcdef";
    buf[pos.*] = '\\';
    buf[pos.* + 1] = 'u';
    buf[pos.* + 2] = hex[(unit >> 12) & 0xf];
    buf[pos.* + 3] = hex[(unit >> 8) & 0xf];
    buf[pos.* + 4] = hex[(unit >> 4) & 0xf];
    buf[pos.* + 5] = hex[unit & 0xf];
    pos.* += 6;
}

/// Write a JSON-escaped string with surrounding quotes to the buffer.
///
/// Reservation is the UNESCAPED size (`len + 2`), not the `\uXXXX` worst case.
/// The old `len * 6 + 2` reservation meant a 64 KiB body demanded a ~394 KB
/// buffer to produce ~65 KB of JSON — a 6x oversized large-block allocation on
/// the process allocator, once per request, from every worker thread at once.
/// Escapes are handled by growing lazily inside the loop, which for the
/// overwhelming majority of payloads (plain text, no control characters) never
/// fires. A separate escape PRE-scan was measured and rejected: the extra
/// read pass over the payload costs more than the oversized allocation saves
/// (5.67 → 7.31 µs per 64 KiB call), so the scan stays fused with the copy.
///
/// Loop invariant, established by the initial reserve and restored by the
/// escape branch: `buf.len - pos >= (bytes of `str` still unwritten) + 1`,
/// i.e. the remainder always fits unescaped plus the closing quote.
pub fn jsonWriteString(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, str: []const u8) bool {
    if (!jsonEnsureSpace(buf, pos, heap_buf, str.len + 2)) return false;

    buf.*[pos.*] = '"';
    pos.* += 1;

    const simd_width = 16;
    var i: usize = 0;

    // SIMD fast path: check 16 bytes at a time. The invariant guarantees room
    // for a clean 16-byte copy, so no per-iteration capacity check is needed.
    while (i + simd_width <= str.len) : (i += simd_width) {
        const chunk: @Vector(simd_width, u8) = str[i..][0..simd_width].*;
        const ctrl_mask = chunk < @as(@Vector(simd_width, u8), @splat(0x20));
        const quote_mask = chunk == @as(@Vector(simd_width, u8), @splat('"'));
        const bslash_mask = chunk == @as(@Vector(simd_width, u8), @splat('\\'));
        const any_special = @reduce(.Or, ctrl_mask) or @reduce(.Or, quote_mask) or @reduce(.Or, bslash_mask);

        if (!any_special) {
            @memcpy(buf.*[pos.*..][0..simd_width], str[i..][0..simd_width]);
            pos.* += simd_width;
        } else {
            // This chunk can expand up to 6x. Reserve that plus the untouched
            // remainder and the closing quote, restoring the invariant.
            const rest = str.len - i - simd_width;
            if (!jsonEnsureSpace(buf, pos, heap_buf, simd_width * 6 + rest + 1)) return false;
            for (str[i..][0..simd_width]) |ch| jsonWriteEscaped(buf.*, pos, ch);
        }
    }

    // Scalar remainder
    while (i < str.len) : (i += 1) {
        const ch = str[i];
        if (ch >= 0x20 and ch != '"' and ch != '\\') {
            buf.*[pos.*] = ch;
            pos.* += 1;
        } else {
            if (!jsonEnsureSpace(buf, pos, heap_buf, 6 + (str.len - i - 1) + 1)) return false;
            jsonWriteEscaped(buf.*, pos, ch);
        }
    }

    buf.*[pos.*] = '"';
    pos.* += 1;
    return true;
}

pub fn jsonWrite(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, data: []const u8) bool {
    if (!jsonEnsureSpace(buf, pos, heap_buf, data.len)) return false;
    @memcpy(buf.*[pos.*..][0..data.len], data);
    pos.* += data.len;
    return true;
}

pub fn jsonWriteByte(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, byte: u8) bool {
    if (!jsonEnsureSpace(buf, pos, heap_buf, 1)) return false;
    buf.*[pos.*] = byte;
    pos.* += 1;
    return true;
}

pub fn jsonEnsureSpace(buf: *[]u8, pos: *usize, heap_buf: *?[]u8, needed: usize) bool {
    if (pos.* + needed <= buf.*.len) return true;
    // Grow buffer
    const new_size = @max(buf.*.len * 2, pos.* + needed + 1024);
    const new_buf = std.heap.c_allocator.alloc(u8, new_size) catch return false;
    @memcpy(new_buf[0..pos.*], buf.*[0..pos.*]);
    if (heap_buf.*) |old| std.heap.c_allocator.free(old);
    heap_buf.* = new_buf;
    buf.* = new_buf;
    return true;
}

/// `json.dumps`, resolved once for the process and pinned.
///
/// The slot holds zero, `RESOLVE_FAILED`, or the pinned callable, on the same
/// three-way discipline as the type cache above. Every caller here is a
/// fallback, so the cadence is "per value the native writer could not name" —
/// which for a template rendering a value with no JSON form, or for a body
/// holding a circular reference, is once per render from every worker thread
/// at once. An import is a `sys.modules` dict lookup plus an incref and a
/// decref of the module, and a `getattr` another pair on the function; pinning
/// what is published removes both for good.
var json_dumps_slot: std.atomic.Value(usize) = std.atomic.Value(usize).init(0);

/// The pinned `json.dumps`, or null when it cannot be had. Requires no pending
/// exception — an import made with the error indicator set reports the failure
/// against `__import__` rather than against the value that caused it.
pub fn jsonDumpsCallable() ?*c.PyObject {
    const cached = json_dumps_slot.load(.acquire);
    if (cached == RESOLVE_FAILED) return null;
    if (cached != 0) return @ptrFromInt(cached);
    if (c.PyErr_Occurred() != null) return null;
    const json_mod = c.PyImport_ImportModule("json") orelse {
        c.PyErr_Clear();
        json_dumps_slot.store(RESOLVE_FAILED, .release);
        return null;
    };
    defer c.Py_DecRef(json_mod);
    // attr-name: once: json.dumps is resolved a single time and pinned.
    const dumps_fn = c.PyObject_GetAttrString(json_mod, "dumps") orelse {
        c.PyErr_Clear();
        json_dumps_slot.store(RESOLVE_FAILED, .release);
        return null;
    };
    lifetime.pin(dumps_fn);
    json_dumps_slot.store(@intFromPtr(dumps_fn), .release);
    return dumps_fn;
}

/// Reach json.dumps for the cases the native serializer cannot name itself.
/// Every call into Python here reports "a result with an exception set" if one
/// is already pending, blaming the callable for a failure that happened
/// somewhere else, so refuse rather than mask it.
fn jsonDumpsFallback(obj: ?*c.PyObject) ?*c.PyObject {
    if (c.PyErr_Occurred() != null) return null;
    const dumps_fn = jsonDumpsCallable() orelse return null;
    const call_args = c.PyTuple_Pack(1, obj) orelse return null;
    defer c.Py_DecRef(call_args);
    const result = c.PyObject_Call(dumps_fn, call_args, null) orelse return null;
    defer c.Py_DecRef(result);
    // `result.encode("utf-8")`, without looking `encode` up: `json.dumps`
    // returns a str, and the strict UTF-8 codec is what that method runs (a
    // non-str is refused by the call itself with a TypeError).
    return c.PyUnicode_AsUTF8String(result);
}

/// Release a buffer this writer grew past the one the caller supplied.
///
/// `jsonEnsureSpace` allocates with the process allocator directly, so a
/// caller that starts the writer on its own stack buffer returns the grown
/// one here rather than guessing which allocator produced it — db.zig's
/// parameter buffers grow through a different allocator and freeing one with
/// the other is a crash under the safety build.
pub fn freeGrown(grown: []u8) void {
    std.heap.c_allocator.free(grown);
}
